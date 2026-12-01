import json
import logging
import uuid
from collections import defaultdict
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, ExpressionWrapper, F, Q
from django.db.models.aggregates import Count
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.views.generic import FormView, RedirectView, TemplateView, View
from django.views.generic.detail import SingleObjectMixin

from distributions.models import TemporalDistribution
from distributions.plots import DoughnutChart
from processes.models import Process
from utils.file_export.views import (
    GenericUserCreatedObjectExportView,
    SingleObjectFileExportView,
)
from utils.modal import BSModalFormView, BSModalUpdateView
from utils.object_management.access import (
    UserCreatedObjectReadAccessMixin,
    UserOwnsObjectMixin,
)
from utils.object_management.models import ReviewAction, UserCreatedObject
from utils.object_management.permissions import (
    filter_queryset_for_user,
    get_object_policy,
    user_is_moderator_for_model,
    visible_related_object,
)
from utils.object_management.policy import decide
from utils.object_management.services import (
    authorize_create,
    content_mutation,
    record_creation,
    validate_references,
)
from utils.object_management.views import (
    PrivateObjectFilterView,
    PublishedObjectFilterView,
    ReviewItemDetailView,
    ReviewObjectFilterView,
    ReviewObjectListView,
    UserCreatedObjectAutocompleteView,
    UserCreatedObjectCreateView,
    UserCreatedObjectDetailView,
    UserCreatedObjectModalCreateView,
    UserCreatedObjectModalDeleteView,
    UserCreatedObjectModalDetailView,
    UserCreatedObjectModalUpdateView,
    UserCreatedObjectUpdateView,
    WorkspaceSectionUpdateMixin,
)
from utils.properties.models import Unit
from utils.properties.units import UnitConversionError
from utils.views import NextOrSuccessUrlMixin, get_safe_next_url

from .composition_normalization import (
    get_sample_composition_settings_by_group,
    get_sample_normalized_compositions,
    get_sorted_component_measurements,
    to_weight_percent,
)
from .filters import (
    AnalyticalMethodListFilter,
    MaterialCategoryListFilter,
    MaterialComponentGroupListFilter,
    MaterialComponentListFilter,
    MaterialListFilter,
    MaterialPropertyListFilter,
    PublishedSampleFilter,
    SampleFilter,
    SampleGroupFilter,
    SampleSeriesFilter,
    UserOwnedSampleFilter,
    sampled_substrate_material_q,
)
from .forms import (
    SAMPLE_SECTIONS,
    AddCompositionModalForm,
    AddSeasonalVariationForm,
    AnalyticalMethodModelForm,
    ComponentGroupModalModelForm,
    ComponentGroupModelForm,
    ComponentMeasurementModalModelForm,
    ComponentMeasurementModelForm,
    ComponentModalModelForm,
    ComponentModelForm,
    Composition,
    CompositionModalModelForm,
    CompositionModelForm,
    MaterialCategoryModalModelForm,
    MaterialCategoryModelForm,
    MaterialModalModelForm,
    MaterialModelForm,
    MaterialPropertyModalModelForm,
    MaterialPropertyModelForm,
    MaterialPropertyValueModalModelForm,
    MaterialPropertyValueModelForm,
    SampleAddCompositionForm,
    SampleGroupModalModelForm,
    SampleGroupModelForm,
    SampleImportUploadForm,
    SampleMaintenanceForm,
    SampleModalModelForm,
    SampleQuickCreateForm,
    SampleSectionFormSet,
    SampleSeriesAddTemporalDistributionModalModelForm,
    SampleSeriesModalModelForm,
    SampleSeriesModelForm,
)
from .models import (
    AnalyticalMethod,
    ComponentMeasurement,
    Material,
    MaterialCategory,
    MaterialComponent,
    MaterialComponentGroup,
    MaterialProperty,
    MaterialPropertyValue,
    Sample,
    SampleGroup,
    SampleSeries,
    get_or_create_sample_substrate_category,
)
from .permissions import can_add_data_to_sample
from .sample_import import (
    SAMPLE_IMPORT_COLUMNS,
    SampleImportValidationError,
    execute_sample_import,
    prepare_sample_import,
)
from .serializers import (
    SampleModelSerializer,
)

logger = logging.getLogger(__name__)

# Maximum number of related records listed on detail pages before a
# "more" note points to the corresponding filtered list view.
DETAIL_RELATED_LIMIT = 25


def _capped_related(queryset):
    """
    Slice a related-object queryset to DETAIL_RELATED_LIMIT.

    Returns (items, total, more) so detail templates can render a bounded
    list alongside the true count and the number of records not shown.
    """
    total = queryset.count()
    return queryset[:DETAIL_RELATED_LIMIT], total, max(total - DETAIL_RELATED_LIMIT, 0)


def _visible_or_none(model, obj, user):
    if obj is None:
        return None
    queryset = model.objects.filter(pk=obj.pk)
    visible = filter_queryset_for_user(queryset, user).first()
    if (
        visible is None
        and obj.publication_status == UserCreatedObject.STATUS_PRIVATE
        and user_is_moderator_for_model(user, model)
    ):
        return queryset.first()
    return visible


class MaterialsExplorerView(TemplateView):
    template_name = "materials_explorer.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["material_count"] = Material.objects.filter(
            publication_status="published"
        ).count()
        context["category_count"] = MaterialCategory.objects.filter(
            publication_status="published"
        ).count()
        context["sample_count"] = Sample.objects.filter(
            publication_status="published"
        ).count()
        context["series_count"] = SampleSeries.objects.filter(
            publication_status="published"
        ).count()
        context["sample_group_count"] = SampleGroup.objects.filter(
            publication_status="published"
        ).count()
        context["method_count"] = AnalyticalMethod.objects.filter(
            publication_status="published"
        ).count()
        context["component_count"] = MaterialComponent.objects.filter(
            publication_status="published"
        ).count()
        context["group_count"] = MaterialComponentGroup.objects.filter(
            publication_status="published"
        ).count()
        context["property_count"] = MaterialProperty.objects.filter(
            publication_status="published"
        ).count()
        return context


class MaterialsDiagramView(TemplateView):
    template_name = "materials_diagram.html"


# ----------- Material Category CRUD ----------------------------------------------------------------------------------
# ---------------------------------------------------------------------------------------------------------------------


class MaterialCategoryPublishedListView(PublishedObjectFilterView):
    model = MaterialCategory
    filterset_class = MaterialCategoryListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialCategoryPrivateListView(PrivateObjectFilterView):
    model = MaterialCategory
    filterset_class = MaterialCategoryListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialCategoryReviewListView(ReviewObjectListView):
    model = MaterialCategory
    explorer_url = reverse_lazy("materials-explorer")


class MaterialCategoryCreateView(UserCreatedObjectCreateView):
    form_class = MaterialCategoryModelForm
    permission_required = "materials.add_materialcategory"


class MaterialCategoryModalCreateView(UserCreatedObjectModalCreateView):
    form_class = MaterialCategoryModalModelForm
    permission_required = "materials.add_materialcategory"


class MaterialCategoryDetailView(UserCreatedObjectDetailView):
    model = MaterialCategory

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        materials = filter_queryset_for_user(
            Material.objects.filter(categories=self.object), user
        ).order_by("name", "pk")
        (
            context["related_materials"],
            context["related_materials_total"],
            context["related_materials_more"],
        ) = _capped_related(materials)
        context["related_materials_published_total"] = materials.filter(
            publication_status="published"
        ).count()
        context["related_materials_list_url"] = (
            f"{reverse('material-list')}?category={self.object.pk}"
        )
        components = filter_queryset_for_user(
            MaterialComponent.objects.filter(categories=self.object), user
        ).order_by("name", "pk")
        (
            context["related_components"],
            context["related_components_total"],
            context["related_components_more"],
        ) = _capped_related(components)
        context["related_components_published_total"] = components.filter(
            publication_status="published"
        ).count()
        context["related_components_list_url"] = (
            f"{reverse('materialcomponent-list')}?category={self.object.pk}"
        )
        return context


class MaterialCategoryModalDetailView(UserCreatedObjectModalDetailView):
    template_name = "modal_detail.html"
    model = MaterialCategory
    permission_required = set()


class MaterialCategoryUpdateView(UserCreatedObjectUpdateView):
    model = MaterialCategory
    form_class = MaterialCategoryModelForm


class MaterialCategoryModalUpdateView(UserCreatedObjectModalUpdateView):
    model = MaterialCategory
    form_class = MaterialCategoryModalModelForm


class MaterialCategoryModalDeleteView(UserCreatedObjectModalDeleteView):
    model = MaterialCategory


class MaterialCategoryAutocompleteView(UserCreatedObjectAutocompleteView):
    model = MaterialCategory


class MaterialPublishedListView(PublishedObjectFilterView):
    model = Material
    filterset_class = MaterialListFilter
    queryset = Material.objects.prefetch_related("categories")
    template_name = "materials/material_list.html"
    explorer_url = reverse_lazy("materials-explorer")


class MaterialPrivateListView(PrivateObjectFilterView):
    model = Material
    filterset_class = MaterialListFilter
    queryset = Material.objects.prefetch_related("categories")
    template_name = "materials/material_list.html"
    explorer_url = reverse_lazy("materials-explorer")


class MaterialReviewListView(ReviewObjectFilterView):
    model = Material
    filterset_class = MaterialListFilter
    queryset = Material.objects.prefetch_related("categories")
    template_name = "materials/material_list.html"
    explorer_url = reverse_lazy("materials-explorer")


class MaterialCreateView(UserCreatedObjectCreateView):
    form_class = MaterialModelForm
    permission_required = "materials.add_material"


class MaterialModalCreateView(UserCreatedObjectModalCreateView):
    form_class = MaterialModalModelForm
    permission_required = "materials.add_material"


class MaterialDetailView(UserCreatedObjectDetailView):
    model = Material

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        series = filter_queryset_for_user(
            self.object.sample_series.all(), user
        ).order_by("name", "pk")
        (
            context["related_series"],
            context["related_series_total"],
            context["related_series_more"],
        ) = _capped_related(series)
        context["related_series_published_total"] = series.filter(
            publication_status="published"
        ).count()
        context["related_series_list_url"] = (
            f"{reverse('sampleseries-list')}?material={self.object.pk}"
        )
        samples = (
            filter_queryset_for_user(self.object.samples.all(), user)
            .select_related("series")
            .order_by("name", "pk")
        )
        (
            context["related_samples"],
            context["related_samples_total"],
            context["related_samples_more"],
        ) = _capped_related(samples)
        context["related_samples_published_total"] = samples.filter(
            publication_status="published"
        ).count()
        context["related_samples_list_url"] = (
            f"{reverse('sample-list')}?substrate_material={self.object.pk}"
        )
        processes = filter_queryset_for_user(
            Process.objects.filter(
                pk__in=self.object.process_materials.values("process_id")
            ),
            user,
        ).order_by("name", "pk")
        (
            context["related_processes"],
            context["related_processes_total"],
            context["related_processes_more"],
        ) = _capped_related(processes)
        context["related_processes_published_total"] = processes.filter(
            publication_status="published"
        ).count()
        context["related_processes_list_url"] = (
            f"{reverse('processes:process-list')}?material={self.object.pk}"
        )
        return context


class MaterialModalDetailView(UserCreatedObjectModalDetailView):
    model = Material


class MaterialUpdateView(UserCreatedObjectUpdateView):
    model = Material
    form_class = MaterialModelForm


class MaterialModalUpdateView(UserCreatedObjectModalUpdateView):
    model = Material
    form_class = MaterialModalModelForm


class MaterialModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Material


# ----------- Material Utils -------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Material


class SampleSubstrateMaterialAutocompleteView(UserCreatedObjectAutocompleteView):
    """Autocomplete for sample substrate materials restricted to substrate category."""

    model = Material

    def get_queryset(self):
        queryset = super().get_queryset()
        substrate_category, _ = get_or_create_sample_substrate_category()
        return queryset.filter(categories=substrate_category).distinct()


class SampleFilterSubstrateMaterialAutocompleteView(UserCreatedObjectAutocompleteView):
    """Autocomplete for materials available in the sample filter."""

    model = Material

    def get_queryset(self):
        queryset = super().get_queryset()
        substrate_category, _ = get_or_create_sample_substrate_category()
        return queryset.filter(
            sampled_substrate_material_q(substrate_category)
        ).distinct()


class SampleSubstrateMaterialQuickCreateView(LoginRequiredMixin, View):
    """Create a substrate material directly from the sample form autocomplete.

    New materials are persisted inside the authorized create boundary
    (``authorize_create`` + reference validation + ``created`` audit). When
    an existing owner material is reused, attaching the substrate category
    is a content edit and runs inside ``content_mutation`` on that root.
    """

    def get_owner_material(self, name):
        return Material.objects.filter(
            owner=self.request.user,
            name__iexact=name,
        ).first()

    def post(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {}

        name = " ".join(str(payload.get("name", "")).split())
        if not name:
            return JsonResponse(
                {"error": "A non-empty substrate name is required."},
                status=400,
            )

        substrate_category, _ = get_or_create_sample_substrate_category()
        published_material = Material.objects.filter(
            name__iexact=name,
            publication_status=Material.STATUS_PUBLISHED,
        ).first()
        if published_material is not None:
            return JsonResponse(
                {
                    "error": (
                        "A published material with this name already exists. "
                        "Use the existing published record."
                    ),
                    "id": published_material.pk,
                    "name": published_material.name,
                },
                status=400,
            )

        material = self.get_owner_material(name)
        created = False
        if material is None:
            try:
                with transaction.atomic():
                    actor = authorize_create(request.user, Material)
                    validate_references(actor, {"categories": [substrate_category]})
                    material = Material.objects.create(owner=actor, name=name)
                    material.categories.add(substrate_category)
                    record_creation(actor, material)
                created = True
            except IntegrityError:
                material = self.get_owner_material(name)
                if material is None:
                    raise
            except PermissionDenied as exc:
                return JsonResponse({"error": str(exc)}, status=403)

        if (
            not created
            and not material.categories.filter(pk=substrate_category.pk).exists()
        ):
            try:
                with content_mutation(
                    request.user, material, action="edit"
                ) as locked_material:
                    validate_references(
                        request.user, {"categories": [substrate_category]}
                    )
                    locked_material.categories.add(substrate_category)
            except PermissionDenied as exc:
                return JsonResponse({"error": str(exc)}, status=403)

        return JsonResponse(
            {
                "id": material.pk,
                "name": material.name,
                "label": material.name,
                "text": material.name,
            },
            status=201 if created else 200,
        )


# ----------- Material Component CRUD ----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ComponentPublishedListView(PublishedObjectFilterView):
    model = MaterialComponent
    filterset_class = MaterialComponentListFilter
    explorer_url = reverse_lazy("materials-explorer")


class ComponentPrivateListView(PrivateObjectFilterView):
    model = MaterialComponent
    filterset_class = MaterialComponentListFilter
    explorer_url = reverse_lazy("materials-explorer")


class ComponentReviewListView(ReviewObjectListView):
    model = MaterialComponent
    explorer_url = reverse_lazy("materials-explorer")


class ComponentCreateView(UserCreatedObjectCreateView):
    form_class = ComponentModelForm
    permission_required = "materials.add_materialcomponent"


class ComponentModalCreateView(UserCreatedObjectModalCreateView):
    form_class = ComponentModalModelForm
    permission_required = "materials.add_materialcomponent"


class ComponentDetailView(UserCreatedObjectDetailView):
    model = MaterialComponent

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        obj = self.object
        canonical = obj.canonical_component
        comparable_ids = MaterialComponent.objects.filter(
            Q(pk=canonical.pk) | Q(comparable_component=canonical)
        ).values_list("pk", flat=True)
        context["canonical_component"] = (
            _visible_or_none(MaterialComponent, canonical, user)
            if canonical.pk != obj.pk
            else None
        )
        context["basis_component"] = _visible_or_none(
            MaterialComponent, obj.basis_component, user
        )
        derived_components = filter_queryset_for_user(
            MaterialComponent.objects.filter(basis_component=obj), user
        ).order_by("name", "pk")
        (
            context["derived_components"],
            context["derived_components_total"],
            context["derived_components_more"],
        ) = _capped_related(derived_components)
        context["derived_components_published_total"] = derived_components.filter(
            publication_status="published"
        ).count()
        context["derived_components_list_url"] = (
            f"{reverse('materialcomponent-list')}?basis_component={obj.pk}"
        )
        comparable_variants = filter_queryset_for_user(
            MaterialComponent.objects.filter(comparable_component=obj), user
        ).order_by("name", "pk")
        (
            context["comparable_variants"],
            context["comparable_variants_total"],
            context["comparable_variants_more"],
        ) = _capped_related(comparable_variants)
        context["comparable_variants_published_total"] = comparable_variants.filter(
            publication_status="published"
        ).count()
        context["comparable_variants_list_url"] = (
            f"{reverse('materialcomponent-list')}?comparable_component={obj.pk}"
        )
        related_groups = (
            filter_queryset_for_user(
                MaterialComponentGroup.objects.filter(
                    component_measurements__component_id__in=comparable_ids
                ),
                user,
            )
            .distinct()
            .order_by("name", "pk")
        )
        (
            context["related_groups"],
            context["related_groups_total"],
            context["related_groups_more"],
        ) = _capped_related(related_groups)
        context["related_groups_published_total"] = related_groups.filter(
            publication_status="published"
        ).count()
        context["related_groups_list_url"] = (
            f"{reverse('materialcomponentgroup-list')}?component={obj.pk}"
        )
        samples = (
            filter_queryset_for_user(
                Sample.objects.filter(
                    component_measurements__component_id__in=comparable_ids
                ),
                user,
            )
            .distinct()
            .select_related("material", "series")
            .order_by("name", "pk")
        )
        (
            context["related_samples"],
            context["related_samples_total"],
            context["related_samples_more"],
        ) = _capped_related(samples)
        context["related_samples_published_total"] = samples.filter(
            publication_status="published"
        ).count()
        context["related_samples_list_url"] = (
            f"{reverse('sample-list')}?raw_parameter={self.object.pk}"
        )
        return context


class ComponentModalDetailView(UserCreatedObjectModalDetailView):
    model = MaterialComponent


class ComponentUpdateView(UserCreatedObjectUpdateView):
    model = MaterialComponent
    form_class = ComponentModelForm


class ComponentModalUpdateView(UserCreatedObjectModalUpdateView):
    model = MaterialComponent
    form_class = ComponentModalModelForm


class ComponentModalDeleteView(UserCreatedObjectModalDeleteView):
    model = MaterialComponent


# ----------- Material Component Utils ---------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ComponentAutocompleteView(UserCreatedObjectAutocompleteView):
    model = MaterialComponent


# ----------- Material Component Groups CRUD----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialComponentGroupPublishedListView(PublishedObjectFilterView):
    model = MaterialComponentGroup
    filterset_class = MaterialComponentGroupListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialComponentGroupPrivateListView(PrivateObjectFilterView):
    model = MaterialComponentGroup
    filterset_class = MaterialComponentGroupListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialComponentGroupReviewListView(ReviewObjectListView):
    model = MaterialComponentGroup
    explorer_url = reverse_lazy("materials-explorer")


class MaterialComponentGroupCreateView(UserCreatedObjectCreateView):
    form_class = ComponentGroupModelForm
    permission_required = "materials.add_materialcomponentgroup"


class MaterialComponentGroupModalCreateView(UserCreatedObjectModalCreateView):
    form_class = ComponentGroupModalModelForm
    permission_required = "materials.add_materialcomponentgroup"


class MaterialComponentGroupDetailView(UserCreatedObjectDetailView):
    model = MaterialComponentGroup

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        obj = self.object
        related_components = (
            filter_queryset_for_user(
                MaterialComponent.objects.filter(component_measurements__group=obj),
                user,
            )
            .distinct()
            .order_by("name", "pk")
        )
        (
            context["related_components"],
            context["related_components_total"],
            context["related_components_more"],
        ) = _capped_related(related_components)
        context["related_components_published_total"] = related_components.filter(
            publication_status="published"
        ).count()
        context["related_components_list_url"] = (
            f"{reverse('materialcomponent-list')}?component_group={obj.pk}"
        )
        samples = (
            filter_queryset_for_user(
                Sample.objects.filter(
                    Q(component_measurements__group=obj) | Q(compositions__group=obj)
                ),
                user,
            )
            .distinct()
            .select_related("material", "series")
            .order_by("name", "pk")
        )
        (
            context["related_samples"],
            context["related_samples_total"],
            context["related_samples_more"],
        ) = _capped_related(samples)
        context["related_samples_published_total"] = samples.filter(
            publication_status="published"
        ).count()
        context["related_samples_list_url"] = (
            f"{reverse('sample-list')}?component_group={self.object.pk}"
        )
        return context


class MaterialComponentGroupModalDetailView(UserCreatedObjectModalDetailView):
    model = MaterialComponentGroup


class MaterialComponentGroupUpdateView(UserCreatedObjectUpdateView):
    model = MaterialComponentGroup
    form_class = ComponentGroupModelForm


class MaterialComponentGroupModalUpdateView(UserCreatedObjectModalUpdateView):
    model = MaterialComponentGroup
    form_class = ComponentGroupModalModelForm


class MaterialComponentGroupModalDeleteView(UserCreatedObjectModalDeleteView):
    model = MaterialComponentGroup


class MaterialComponentGroupAutocompleteView(UserCreatedObjectAutocompleteView):
    model = MaterialComponentGroup


# ----------- Material Property CRUD -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialPropertyPublishedListView(PublishedObjectFilterView):
    model = MaterialProperty
    filterset_class = MaterialPropertyListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialPropertyPrivateListView(PrivateObjectFilterView):
    model = MaterialProperty
    filterset_class = MaterialPropertyListFilter
    explorer_url = reverse_lazy("materials-explorer")


class MaterialPropertyReviewListView(ReviewObjectListView):
    model = MaterialProperty
    explorer_url = reverse_lazy("materials-explorer")


class MaterialPropertyCreateView(UserCreatedObjectCreateView):
    form_class = MaterialPropertyModelForm
    permission_required = "materials.add_materialproperty"


class MaterialPropertyModalCreateView(UserCreatedObjectModalCreateView):
    form_class = MaterialPropertyModalModelForm
    permission_required = "materials.add_materialproperty"


class MaterialPropertyDetailView(UserCreatedObjectDetailView):
    model = MaterialProperty

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        obj = self.object
        canonical = obj.canonical_property
        comparable_ids = MaterialProperty.objects.filter(
            Q(pk=canonical.pk) | Q(comparable_property=canonical)
        ).values_list("pk", flat=True)
        context["canonical_property"] = (
            _visible_or_none(MaterialProperty, canonical, user)
            if canonical.pk != obj.pk
            else None
        )
        context["basis_component"] = _visible_or_none(
            MaterialComponent, obj.default_basis_component, user
        )
        comparable_variants = filter_queryset_for_user(
            MaterialProperty.objects.filter(comparable_property=obj), user
        ).order_by("name", "pk")
        (
            context["comparable_variants"],
            context["comparable_variants_total"],
            context["comparable_variants_more"],
        ) = _capped_related(comparable_variants)
        context["comparable_variants_published_total"] = comparable_variants.filter(
            publication_status="published"
        ).count()
        context["comparable_variants_list_url"] = (
            f"{reverse('materialproperty-list')}?comparable_property={obj.pk}"
        )
        samples = (
            filter_queryset_for_user(
                Sample.objects.filter(property_values__property_id__in=comparable_ids),
                user,
            )
            .distinct()
            .select_related("material", "series")
            .order_by("name", "pk")
        )
        (
            context["related_samples"],
            context["related_samples_total"],
            context["related_samples_more"],
        ) = _capped_related(samples)
        context["related_samples_published_total"] = samples.filter(
            publication_status="published"
        ).count()
        context["related_samples_list_url"] = (
            f"{reverse('sample-list')}?parameter={self.object.pk}"
        )
        return context


class MaterialPropertyModalDetailView(UserCreatedObjectModalDetailView):
    model = MaterialProperty


class MaterialPropertyUpdateView(UserCreatedObjectUpdateView):
    model = MaterialProperty
    form_class = MaterialPropertyModelForm


class MaterialPropertyModalUpdateView(UserCreatedObjectModalUpdateView):
    model = MaterialProperty
    form_class = MaterialPropertyModalModelForm


class MaterialPropertyModalDeleteView(UserCreatedObjectModalDeleteView):
    model = MaterialProperty


class MaterialPropertyAutocompleteView(UserCreatedObjectAutocompleteView):
    model = MaterialProperty


# ----------- Material Property Value CRUD -----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleBoundCreateMixin(UserPassesTestMixin):
    sample = None
    sample_query_param = "sample"
    sample_url_kwarg = None

    def dispatch(self, request, *args, **kwargs):
        self.sample = self.get_sample()
        return super().dispatch(request, *args, **kwargs)

    def get_sample(self):
        if self.sample is not None:
            return self.sample

        sample_pk = None
        if self.sample_url_kwarg:
            sample_pk = self.kwargs.get(self.sample_url_kwarg)
        if not sample_pk:
            sample_pk = self.request.GET.get(
                self.sample_query_param
            ) or self.request.POST.get(self.sample_query_param)
        if not sample_pk:
            raise Http404("Sample query parameter is required.")

        self.sample = get_object_or_404(Sample, pk=sample_pk)
        return self.sample

    def test_func(self):
        return can_add_data_to_sample(
            self.request.user, self.get_policy_model(), self.sample, None
        )

    def form_valid(self, form):
        form.instance.sample = self.sample
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["related_sample"] = self.sample
        return context

    def get_success_url(self):
        next_url = get_safe_next_url(self.request)
        return next_url if next_url else self.sample.get_absolute_url()


class MaterialPropertyValueCreateView(
    SampleBoundCreateMixin, UserCreatedObjectCreateView
):
    model = MaterialPropertyValue
    form_class = MaterialPropertyValueModelForm
    permission_required = "materials.add_materialpropertyvalue"


class MaterialPropertyValueDetailView(
    UserCreatedObjectReadAccessMixin, SingleObjectMixin, RedirectView
):
    model = MaterialPropertyValue
    query_string = True

    def get_redirect_url(self, *args, **kwargs):
        return self.get_object().get_absolute_url()


class MaterialPropertyValueModalDeleteView(UserCreatedObjectModalDeleteView):
    model = MaterialPropertyValue

    def get_success_url(self):
        next_url = self.get_next_url()
        if next_url:
            return next_url
        related_sample = self.object.related_sample
        if related_sample is None:
            return ""
        return reverse("sample-detail", kwargs={"pk": related_sample.pk})


class MaterialPropertyValueUpdateView(UserCreatedObjectUpdateView):
    model = MaterialPropertyValue
    form_class = MaterialPropertyValueModelForm


class ComponentMeasurementCreateView(
    SampleBoundCreateMixin, UserCreatedObjectCreateView
):
    model = ComponentMeasurement
    form_class = ComponentMeasurementModelForm
    permission_required = "materials.add_componentmeasurement"


class ComponentMeasurementDetailView(
    UserCreatedObjectReadAccessMixin, SingleObjectMixin, RedirectView
):
    model = ComponentMeasurement
    query_string = True

    def get_redirect_url(self, *args, **kwargs):
        return self.get_object().get_absolute_url()


class ComponentMeasurementUpdateView(UserCreatedObjectUpdateView):
    model = ComponentMeasurement
    form_class = ComponentMeasurementModelForm


class ComponentMeasurementModalUpdateView(UserCreatedObjectModalUpdateView):
    model = ComponentMeasurement
    form_class = ComponentMeasurementModalModelForm


class ComponentMeasurementModalDeleteView(UserCreatedObjectModalDeleteView):
    model = ComponentMeasurement

    def get_success_url(self):
        next_url = self.get_next_url()
        if next_url:
            return next_url
        return reverse("sample-detail", kwargs={"pk": self.object.sample.pk})


# ----------- Analytical Method CRUD -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class AnalyticalMethodPublishedListView(PublishedObjectFilterView):
    model = AnalyticalMethod
    filterset_class = AnalyticalMethodListFilter
    explorer_url = reverse_lazy("materials-explorer")


class AnalyticalMethodPrivateListView(PrivateObjectFilterView):
    model = AnalyticalMethod
    filterset_class = AnalyticalMethodListFilter
    explorer_url = reverse_lazy("materials-explorer")


class AnalyticalMethodReviewListView(ReviewObjectListView):
    model = AnalyticalMethod
    explorer_url = reverse_lazy("materials-explorer")


class AnalyticalMethodCreateView(UserCreatedObjectCreateView):
    form_class = AnalyticalMethodModelForm
    permission_required = "materials.add_analyticalmethod"


class AnalyticalMethodDetailView(UserCreatedObjectDetailView):
    model = AnalyticalMethod

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        related_samples = (
            Sample.objects.filter(
                Q(property_values__analytical_method=self.object)
                | Q(component_measurements__analytical_method=self.object)
            )
            .select_related("material", "series")
            .distinct()
            .order_by("name", "pk")
        )
        related_samples = filter_queryset_for_user(related_samples, self.request.user)
        (
            context["related_samples"],
            context["related_samples_total"],
            context["related_samples_more"],
        ) = _capped_related(related_samples)
        context["related_samples_published_total"] = related_samples.filter(
            publication_status="published"
        ).count()
        context["related_samples_list_url"] = (
            f"{reverse('sample-list')}?analytical_method={self.object.pk}"
        )
        return context


class AnalyticalMethodModalDetailView(UserCreatedObjectModalDetailView):
    model = AnalyticalMethod


class AnalyticalMethodUpdateView(UserCreatedObjectUpdateView):
    model = AnalyticalMethod
    form_class = AnalyticalMethodModelForm


class AnalyticalMethodModalDeleteView(UserCreatedObjectModalDeleteView):
    model = AnalyticalMethod


class AnalyticalMethodAutocompleteView(UserCreatedObjectAutocompleteView):
    model = AnalyticalMethod


# ----------- Sample Series CRUD ---------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleSeriesPublishedListView(PublishedObjectFilterView):
    model = SampleSeries
    filterset_class = SampleSeriesFilter
    explorer_url = reverse_lazy("materials-explorer")


class SampleSeriesPrivateListView(PrivateObjectFilterView):
    model = SampleSeries
    filterset_class = SampleSeriesFilter
    explorer_url = reverse_lazy("materials-explorer")


class SampleSeriesReviewListView(ReviewObjectFilterView):
    model = SampleSeries
    filterset_class = SampleSeriesFilter
    explorer_url = reverse_lazy("materials-explorer")


class SampleSeriesCreateView(UserCreatedObjectCreateView):
    form_class = SampleSeriesModelForm
    permission_required = "materials.add_sampleseries"


class SampleSeriesModalCreateView(UserCreatedObjectModalCreateView):
    form_class = SampleSeriesModalModelForm
    permission_required = "materials.add_sampleseries"


class SampleSeriesDetailView(UserCreatedObjectDetailView):
    model = SampleSeries

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        visible_samples = filter_queryset_for_user(
            self.object.samples.select_related("timestep__distribution"), user
        ).order_by("name", "pk")
        context["samples_total"] = visible_samples.count()
        distributions = []
        for distribution in self.object.temporal_distributions.all():
            dist_samples = visible_samples.filter(timestep__distribution=distribution)
            total = dist_samples.count()
            distributions.append(
                {
                    "name": distribution.name,
                    "description": distribution.description,
                    "total": total,
                    "samples": dist_samples[:DETAIL_RELATED_LIMIT],
                    "more": max(total - DETAIL_RELATED_LIMIT, 0),
                    "published_total": dist_samples.filter(
                        publication_status="published"
                    ).count(),
                    "list_url": f"{reverse('sample-list')}?series={self.object.pk}",
                }
            )
        context["distributions"] = distributions
        return context


class SampleSeriesModalDetailView(UserCreatedObjectModalDetailView):
    model = SampleSeries


class SampleSeriesUpdateView(UserCreatedObjectUpdateView):
    model = SampleSeries
    form_class = SampleSeriesModelForm


class SampleSeriesModalUpdateView(UserCreatedObjectModalUpdateView):
    model = SampleSeries
    form_class = SampleSeriesModalModelForm


class SampleSeriesModalDeleteView(UserCreatedObjectModalDeleteView):
    model = SampleSeries


# ----------- Sample Series Utils --------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class DuplicateFormContextMixin:
    """Present a duplicate form as creating a new private copy, not an edit."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        title = f"Duplicate {self.object._meta.verbose_name}"
        context.update(
            {
                "object": None,
                "form_title": title,
                "submit_button_text": "Save private copy",
                "form_notice": "Saving creates a new private copy owned by you; "
                "the original is not changed.",
                "breadcrumb_action_label": "Duplicate",
                "breadcrumb_page_title": title,
            }
        )
        return context


class SampleSeriesCreateDuplicateView(
    DuplicateFormContextMixin, UserCreatedObjectUpdateView
):
    model = SampleSeries
    form_class = SampleSeriesModelForm
    object = None
    object_policy_action = "duplicate"
    template_name = "materials/sampleseries_duplicate_form.html"

    def form_valid(self, form):
        # The advisory ``new_version`` decision ran in test_func; here the
        # source row is locked and both the duplicate eligibility and the
        # new root's create capability are re-decided inside the write
        # boundary before ``duplicate()`` persists the whole tree.
        with transaction.atomic():
            source = SampleSeries._base_manager.select_for_update().get(
                pk=self.object.pk
            )
            actor = authorize_create(self.request.user, SampleSeries)
            decision = decide(actor, "new_version", source)
            if not decision.allowed:
                raise PermissionDenied(decision.reason)
            validate_references(actor, form.cleaned_data)
            self.object = source.duplicate(
                creator=actor,
                samples=filter_queryset_for_user(source.samples.all(), actor),
                **form.cleaned_data,
            )
            record_creation(actor, self.object)
            for sample in self.object.samples.all():
                record_creation(actor, sample)
                for child in (
                    *sample.property_values.all(),
                    *sample.component_measurements.all(),
                ):
                    record_creation(actor, child)
        return HttpResponseRedirect(self.get_success_url())


class SampleSeriesModalAddDistributionView(UserCreatedObjectModalUpdateView):
    model = SampleSeries
    form_class = SampleSeriesAddTemporalDistributionModalModelForm

    def form_valid(self, form):
        # Attaching a distribution edits the series root (the M2M edge is
        # part of its tracked content); the referenced distribution needs
        # read access, validated inside the locked boundary.
        distribution = form.cleaned_data["distribution"]
        with content_mutation(
            self.request.user, self.object, action="edit"
        ) as locked_series:
            validate_references(self.request.user, {"distribution": distribution})
            if not locked_series.temporal_distributions.filter(
                pk=distribution.pk
            ).exists():
                locked_series.temporal_distributions.add(distribution)
        return HttpResponseRedirect(self.get_success_url())


class SampleSeriesAutoCompleteView(UserCreatedObjectAutocompleteView):
    model = SampleSeries


# ----------- Sample Group CRUD --------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleGroupPublishedListView(PublishedObjectFilterView):
    model = SampleGroup
    filterset_class = SampleGroupFilter
    queryset = SampleGroup.objects.annotate(
        member_count=Count("samples", filter=Q(samples__publication_status="published"))
    )
    explorer_url = reverse_lazy("materials-explorer")


class SampleGroupPrivateListView(PrivateObjectFilterView):
    model = SampleGroup
    filterset_class = SampleGroupFilter
    queryset = SampleGroup.objects.annotate(member_count=Count("samples"))
    explorer_url = reverse_lazy("materials-explorer")


class SampleGroupReviewListView(ReviewObjectFilterView):
    model = SampleGroup
    filterset_class = SampleGroupFilter
    queryset = SampleGroup.objects.annotate(member_count=Count("samples"))
    explorer_url = reverse_lazy("materials-explorer")


class SampleGroupCreateView(UserCreatedObjectCreateView):
    form_class = SampleGroupModelForm
    permission_required = "materials.add_samplegroup"


class SampleGroupModalCreateView(UserCreatedObjectModalCreateView):
    form_class = SampleGroupModalModelForm
    permission_required = "materials.add_samplegroup"


class SampleGroupDetailView(UserCreatedObjectDetailView):
    model = SampleGroup

    def get_queryset(self):
        return super().get_queryset().prefetch_related("sources")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        if user.is_authenticated:
            visible_samples = Sample.objects.accessible_by_user(user).filter(
                sample_groups=self.object
            )
        else:
            visible_samples = self.object.samples.filter(publication_status="published")
        visible_samples = visible_samples.select_related("material", "timestep")
        (
            context["group_samples"],
            context["group_samples_total"],
            context["group_samples_more"],
        ) = _capped_related(visible_samples.order_by("name", "pk"))
        context["group_samples_published_total"] = visible_samples.filter(
            publication_status="published"
        ).count()
        context["group_samples_list_url"] = (
            f"{reverse('sample-list')}?sample_group={self.object.pk}"
            if context["group_samples_published_total"]
            else None
        )
        context["visible_sources"] = list(
            filter_queryset_for_user(self.object.sources.all(), user)
        )
        return context


class SampleGroupModalDetailView(UserCreatedObjectModalDetailView):
    model = SampleGroup


class SampleGroupUpdateView(UserCreatedObjectUpdateView):
    model = SampleGroup
    form_class = SampleGroupModelForm


class SampleGroupModalUpdateView(UserCreatedObjectModalUpdateView):
    model = SampleGroup
    form_class = SampleGroupModalModelForm


class SampleGroupModalDeleteView(UserCreatedObjectModalDeleteView):
    model = SampleGroup


class SampleGroupAutoCompleteView(UserCreatedObjectAutocompleteView):
    model = SampleGroup


class EditableAutocompleteMixin:
    """Restricts autocomplete results to objects the request user may edit."""

    def hook_queryset(self, queryset):
        user = self.request.user
        return super().hook_queryset(queryset).editable_by_user(user)


class EditableSampleGroupAutoCompleteView(
    EditableAutocompleteMixin, SampleGroupAutoCompleteView
):
    pass


# ----------- Sample CRUD ----------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


def _reverse_or_none(name):
    try:
        return reverse(name)
    except NoReverseMatch:
        return None


def get_sample_representation_urls():
    """Return the URLs for the sample representation switcher.

    The switcher offers true peer representations of the same sample dataset
    (list and gallery). The explorer is a separate
    navigation level and is intentionally not part of this set.
    """
    return {
        "public_url": _reverse_or_none("sample-list"),
        "private_url": _reverse_or_none("sample-list-owned"),
        "review_url": _reverse_or_none("sample-list-review"),
        "public_gallery_url": _reverse_or_none("sample-gallery"),
        "private_gallery_url": _reverse_or_none("sample-gallery-owned"),
        "review_gallery_url": _reverse_or_none("sample-gallery-review"),
    }


CARD_COMPONENT_PREVIEW_LIMIT = 3


def build_sample_card_data(samples):
    """Cheap per-sample data signals for list and gallery representations.

    Returns a mapping ``sample_pk -> card dict`` with measurement counts,
    property counts, and a small dominant-component preview. Everything is
    computed in three aggregate queries for the whole page, so cards stay
    affordable even at full pagination size.
    """
    samples = list(samples)
    ids = [sample.pk for sample in samples]

    def empty_card():
        return {
            "measurement_count": 0,
            "property_value_count": 0,
            "component_preview": [],
            "component_preview_overflow": 0,
        }

    cards = {sample.pk: empty_card() for sample in samples}
    if not ids:
        return cards

    measurement_stats = (
        ComponentMeasurement.objects.filter(sample_id__in=ids)
        .values("sample_id")
        .annotate(
            total=Count("id"),
            groups=Count("group", distinct=True),
        )
    )
    for stats in measurement_stats:
        cards[stats["sample_id"]]["measurement_count"] = stats["total"]
        cards[stats["sample_id"]]["groups"] = stats["groups"]

    property_counts = (
        MaterialPropertyValue.objects.filter(sample_id__in=ids)
        .values("sample_id")
        .annotate(total=Count("id"))
    )
    for stats in property_counts:
        cards[stats["sample_id"]]["property_value_count"] = stats["total"]

    peak_percent_by_component = defaultdict(dict)
    for sample_id, component_name, average, unit_symbol, unit_name in (
        ComponentMeasurement.objects.filter(sample_id__in=ids)
        .select_related("unit", "component")
        .values_list(
            "sample_id", "component__name", "average", "unit__symbol", "unit__name"
        )
    ):
        try:
            percent = to_weight_percent(
                Decimal(average), Unit(symbol=unit_symbol, name=unit_name)
            )
        except UnitConversionError:
            continue
        peaks = peak_percent_by_component[sample_id]
        peaks[component_name] = max(peaks.get(component_name, percent), percent)
    for sample_id, peaks in peak_percent_by_component.items():
        card = cards[sample_id]
        ranked = sorted(peaks.items(), key=lambda item: (-item[1], item[0]))
        card["component_preview"] = [
            name for name, _ in ranked[:CARD_COMPONENT_PREVIEW_LIMIT]
        ]
        card["component_preview_overflow"] = max(
            len(ranked) - CARD_COMPONENT_PREVIEW_LIMIT, 0
        )
    for sample in samples:
        sample.card_data = cards[sample.pk]
    return cards


class SampleRepresentationMixin:
    model = Sample
    filterset_class = SampleFilter
    explorer_url = reverse_lazy("materials-explorer")

    def get_queryset(self):
        queryset = (
            super()
            .get_queryset()
            .select_related("material", "series", "timestep")
            .prefetch_related("sources", "property_values")
        )
        # The gallery is a visual representation: without an explicit sort it
        # leads with samples that have a display image (their own or the
        # series') so the cards look appealing out of the box.
        if (
            getattr(self, "representation_mode", "list") == "gallery"
            and not self.get_current_sort()
        ):
            queryset = queryset.annotate(
                has_display_image=ExpressionWrapper(
                    Q(image__gt="") | Q(series__image__gt=""),
                    output_field=BooleanField(),
                )
            ).order_by(F("has_display_image").desc(nulls_last=True), "name", "pk")
        return queryset

    def get_gallery_context_urls(self):
        urls = get_sample_representation_urls()
        return {
            "public_gallery_url": urls["public_gallery_url"],
            "private_gallery_url": urls["private_gallery_url"],
            "review_gallery_url": urls["review_gallery_url"],
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        gallery_urls = self.get_gallery_context_urls()
        context.update(gallery_urls)
        page_objects = (
            context.get("page_obj").object_list
            if context.get("page_obj")
            else context.get("object_list")
        )
        context["sample_cards"] = build_sample_card_data(page_objects or [])
        if getattr(self, "representation_mode", "list") == "gallery":
            context.update(
                {
                    "representation_mode": "gallery",
                    "public_representation_url": gallery_urls["public_gallery_url"]
                    or context.get("public_url"),
                    "private_representation_url": gallery_urls["private_gallery_url"]
                    or context.get("private_url"),
                    "review_representation_url": gallery_urls["review_gallery_url"]
                    or context.get("review_url"),
                }
            )
        return context


class SamplePublishedGalleryView(SampleRepresentationMixin, PublishedObjectFilterView):
    template_name = "materials/sample_gallery.html"
    filterset_class = PublishedSampleFilter
    representation_mode = "gallery"


class SamplePrivateGalleryView(SampleRepresentationMixin, PrivateObjectFilterView):
    template_name = "materials/sample_gallery.html"
    filterset_class = UserOwnedSampleFilter
    representation_mode = "gallery"


class SampleReviewGalleryView(SampleRepresentationMixin, ReviewObjectFilterView):
    template_name = "materials/sample_gallery.html"
    representation_mode = "gallery"


class SamplePublishedListView(SampleRepresentationMixin, PublishedObjectFilterView):
    model = Sample
    filterset_class = PublishedSampleFilter
    explorer_url = reverse_lazy("materials-explorer")


class SamplePrivateListView(SampleRepresentationMixin, PrivateObjectFilterView):
    model = Sample
    filterset_class = UserOwnedSampleFilter
    explorer_url = reverse_lazy("materials-explorer")


class SampleReviewListView(SampleRepresentationMixin, ReviewObjectFilterView):
    model = Sample
    filterset_class = SampleFilter
    explorer_url = reverse_lazy("materials-explorer")


class SampleListFileExportView(GenericUserCreatedObjectExportView):
    model_label = "materials.Sample"


class SampleImportPermissionMixin(UserPassesTestMixin):
    def test_func(self):
        user = self.request.user
        return user.is_authenticated and all(
            user.has_perm(permission)
            for permission in (
                "materials.add_sample",
                "materials.change_sample",
                "materials.add_componentmeasurement",
            )
        )


class SampleImportView(SampleImportPermissionMixin, FormView):
    form_class = SampleImportUploadForm
    template_name = "materials/sample_import_form.html"
    session_key = "materials_sample_import_preview"

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "confirm":
            return self.confirm_import()
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("form_title", "Import samples from file")
        return context

    def form_valid(self, form):
        try:
            plan = prepare_sample_import(form.cleaned_data["file"], self.request.user)
        except SampleImportValidationError as exc:
            form.add_error(None, "The file could not be validated.")
            return self.render_to_response(
                self.get_context_data(form=form, import_issues=exc.issues)
            )

        preview_id = uuid.uuid4().hex
        self.request.session[self.session_key] = {
            "preview_id": preview_id,
            "payload": plan.payload,
            "file_name": plan.file_name,
            "row_count": plan.row_count,
        }
        self.request.session.modified = True
        return render(
            self.request,
            "materials/sample_import_preview.html",
            {"plan": plan, "preview_id": preview_id},
        )

    def confirm_import(self):
        stored = self.request.session.get(self.session_key)
        form = self.get_form()
        if stored is None:
            form.add_error(
                None, "Upload and preview a file before confirming an import."
            )
            return self.render_to_response(self.get_context_data(form=form))
        preview_id = self.request.POST.get("preview_id", "")
        if preview_id != stored.get("preview_id"):
            form.add_error(
                None,
                "This preview is no longer current; upload and preview the file again.",
            )
            return self.render_to_response(self.get_context_data(form=form))
        claim_key = f"materials-sample-import-claim:{self.request.user.pk}:{preview_id}"
        if not cache.add(claim_key, "claimed", timeout=24 * 60 * 60):
            form.add_error(None, "This preview has already been submitted for import.")
            return self.render_to_response(self.get_context_data(form=form))
        try:
            result = execute_sample_import(stored["payload"], self.request.user)
        except SampleImportValidationError as exc:
            cache.delete(claim_key)
            form.add_error(None, "The import could not be completed.")
            return self.render_to_response(
                self.get_context_data(form=form, import_issues=exc.issues)
            )
        except ValidationError as exc:
            cache.delete(claim_key)
            form.add_error(None, exc.messages)
            return self.render_to_response(self.get_context_data(form=form))
        except Exception:
            cache.delete(claim_key)
            raise

        del self.request.session[self.session_key]
        messages.success(
            self.request,
            f"Imported {result.sample_count} sample(s) with "
            f"{result.measurement_count} measurement(s) as private records.",
        )
        return HttpResponseRedirect(reverse("sample-list-owned"))


class SampleImportTemplateView(SampleImportPermissionMixin, View):
    def get(self, request, *args, **kwargs):
        response = HttpResponse(
            "\t".join(SAMPLE_IMPORT_COLUMNS) + "\n",
            content_type="text/tab-separated-values; charset=utf-8",
        )
        response["Content-Disposition"] = (
            'attachment; filename="brit-sample-import-template.tsv"'
        )
        return response


class SampleCreateView(UserCreatedObjectCreateView):
    """Quick-create a private Sample draft, then continue in the workspace."""

    model = Sample
    form_class = SampleQuickCreateForm
    template_name = "materials/sample_form.html"
    permission_required = "materials.add_sample"

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "request": self.request}

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            "form_title": "New sample",
            "submit_button_text": "Save private draft",
            "cancel_url": reverse("sample-list"),
            "object_label": "sample",
        }

    def get_success_url(self):
        return f"{self.object.get_absolute_url()}?mode=edit"


class SampleModalCreateView(UserCreatedObjectModalCreateView):
    form_class = SampleModalModelForm
    permission_required = "materials.add_sample"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class SampleDetailView(UserCreatedObjectDetailView):
    model = Sample
    template_name = "materials/sample_detail_v2.html"

    @staticmethod
    def _build_completeness_checks(
        obj,
        sample_summary,
        property_values,
        component_measurements,
    ):
        has_any_measurement_data = bool(
            sample_summary["component_measurement_count"]
            or sample_summary["property_value_count"]
        )
        methods_complete = (
            has_any_measurement_data
            and all(
                measurement.analytical_method_id
                for measurement in component_measurements
            )
            and all(
                property_value.analytical_method_id
                for property_value in property_values
            )
        )
        units_complete = (
            has_any_measurement_data
            and all(measurement.unit_id for measurement in component_measurements)
            and all(property_value.unit_id for property_value in property_values)
        )

        # Unit/method checks list every section that lacks data so the link can
        # target one the user may edit; without data, either section can fix it.
        def incomplete_sections(field):
            sections = [
                key
                for key, values in (
                    ("measurements", component_measurements),
                    ("properties", property_values),
                )
                if any(getattr(value, field) is None for value in values)
            ]
            return sections or ["measurements", "properties"]

        units_sections = incomplete_sections("unit_id")
        methods_sections = incomplete_sections("analytical_method_id")

        checks = [
            {
                "label": "Description present",
                "complete": bool(obj.description),
                "section": "overview",
            },
            {
                "label": "At least one source linked",
                "complete": bool(sample_summary["sample_source_count"]),
                "section": "sources",
            },
            {
                "label": "At least one raw data group",
                "complete": bool(sample_summary["component_measurement_group_count"]),
                "section": "measurements",
            },
            {
                "label": "Normalization available",
                "complete": bool(sample_summary["composition_count"]),
                "section": "measurements",
            },
            {
                "label": "Units complete",
                "complete": units_complete,
                "section": units_sections[0],
                "fallback_sections": units_sections[1:],
            },
            {
                "label": "Methods complete",
                "complete": methods_complete,
                "section": methods_sections[0],
                "fallback_sections": methods_sections[1:],
            },
        ]
        completed_count = sum(1 for check in checks if check["complete"])
        return {
            "checks": checks,
            "completed_count": completed_count,
            "total_count": len(checks),
            "score": round((completed_count / len(checks)) * 100) if checks else 0,
            "warning_count": len(checks) - completed_count,
        }

    def _build_workflow_summary(self, completeness):
        review_actions = ReviewAction.for_object(self.object)
        review_comment_count = review_actions.filter(
            action=ReviewAction.ACTION_COMMENT
        ).count()
        return {
            "status": self.object.get_publication_status_display(),
            "owner": getattr(self.object.owner, "username", self.object.owner),
            "last_modified": self.object.lastmodified_at,
            "review_comment_count": review_comment_count,
            "validation_warning_count": completeness["warning_count"],
        }

    def _build_composition_charts(self, compositions):
        charts = {}
        for composition in compositions:
            if not composition["shares"]:
                continue
            labels = [share["component_name"] for share in composition["shares"]]
            values = [share["percent"] for share in composition["shares"]]
            chart = DoughnutChart(
                id=f"materialCompositionChart-{composition['id']}",
                title="Composition",
                unit="%",
                labels=labels,
                data=[{"label": "Fraction", "unit": "%", "data": values}],
            )
            chart_dict = chart.as_dict()
            chart_dict["data"]["tooltip_labels"] = [
                f"{label}: {value:.1f} %"
                for label, value in zip(labels, values, strict=True)
            ]
            charts[f"composition-chart-{composition['id']}"] = chart_dict
        return charts

    def _fetch_sample_data(self):
        """Fetch page data once and serialize the sample with it."""
        property_values = (
            self.object.get_property_values_queryset()
            .select_related(
                "property",
                "property__comparable_property",
                "basis_component",
                "analytical_method",
                "unit",
            )
            .prefetch_related("sources")
            .order_by("property__name", "id")
        )
        component_measurements = (
            self.object.component_measurements.select_related(
                "group",
                "component",
                "component__comparable_component",
                "basis_component",
                "analytical_method",
                "unit",
            )
            .prefetch_related("sources")
            .order_by("group__name", "component__name", "id")
        )
        composition_settings_by_group = get_sample_composition_settings_by_group(
            self.object
        )
        component_measurements = get_sorted_component_measurements(
            self.object,
            composition_settings_by_group=composition_settings_by_group,
            component_measurements=component_measurements,
        )
        compositions = get_sample_normalized_compositions(
            self.object,
            component_measurements=component_measurements,
            composition_settings_by_group=composition_settings_by_group,
        )
        data = SampleModelSerializer(
            self.object,
            context={
                "request": self.request,
                "sample_normalized_compositions": compositions,
                "sample_property_values": property_values,
            },
        ).data
        return data, property_values, component_measurements, compositions

    def _build_sample_summary(
        self, component_measurements, property_values, compositions
    ):
        return {
            "component_measurement_count": len(component_measurements),
            "component_measurement_group_count": len(
                {measurement.group_id for measurement in component_measurements}
            ),
            "property_value_count": property_values.count(),
            "composition_count": sum(
                bool(composition["shares"]) for composition in compositions
            ),
            "sample_source_count": self.object.sources.count(),
        }

    @staticmethod
    def _determine_layout_mode(sample_policy):
        return (
            "workspace"
            if any(
                (
                    sample_policy["can_manage_samples"],
                    sample_policy["can_add_property"],
                    sample_policy["can_edit"],
                    sample_policy["can_new_version"],
                    sample_policy["can_delete"],
                    sample_policy["can_submit_review"],
                    sample_policy["can_view_review_feedback"],
                )
            )
            else "explore"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        data, property_values, component_measurements, compositions = (
            self._fetch_sample_data()
        )
        sample_summary = self._build_sample_summary(
            component_measurements, property_values, compositions
        )
        sample_completeness = self._build_completeness_checks(
            self.object,
            sample_summary,
            property_values,
            component_measurements,
        )
        sample_workflow = self._build_workflow_summary(sample_completeness)
        sample_policy = get_object_policy(
            self.request.user, self.object, request=self.request
        )
        sample_layout_mode = self._determine_layout_mode(sample_policy)

        context.update(
            {
                "data": data,
                "property_values": property_values,
                "component_measurements": component_measurements,
                "sample_summary": sample_summary,
                "sample_completeness": sample_completeness,
                "sample_workflow": sample_workflow,
                "sample_layout_mode": sample_layout_mode,
                "sample_region": visible_related_object(
                    self.object.region, self.request.user
                ),
                "sample_site": visible_related_object(
                    self.object.site, self.request.user
                ),
            }
        )

        # Representation switcher context (List / Gallery) so the detail header
        # exposes the same peer-view navigation as the list and gallery pages.
        # No segment is marked active on a detail page (representation_mode is
        # neither 'list' nor 'gallery'). Samples have no map representation.
        context.update(get_sample_representation_urls())
        context.update(
            {
                "representation_mode": "detail",
                "list_type": "published",
                "explorer_url": reverse_lazy("materials-explorer"),
                "public_map_url": None,
                "private_map_url": None,
                "review_map_url": None,
                "sample_nav_scope": self._sample_nav_scope(),
            }
        )

        context.update(
            self._build_v2_context(
                compositions=compositions,
                component_measurements=component_measurements,
                property_values=property_values,
                sample_policy=sample_policy,
            )
        )

        # Turn failing completeness checks into deep links into the matching
        # section editor, but only for sections the user can actually edit.
        editable_section_urls = {
            section["key"]: section["url"]
            for section in context["maintenance_sections"]
        }
        for check in sample_completeness["checks"]:
            if check["complete"]:
                continue
            for section in [check["section"], *check.get("fallback_sections", [])]:
                if section in editable_section_urls:
                    check["section"] = section
                    check["section_url"] = editable_section_urls[section]
                    break

        context["related_groups"] = list(
            filter_queryset_for_user(
                self.object.sample_groups.all(), self.request.user
            ).order_by("name", "pk")
        )

        return context

    def _sample_nav_scope(self):
        """Scope for the detail context-nav links, kept from the return URL.

        List and gallery links on the detail page should return the
        user to the same list scope they came from. The scope is read from the
        validated same-host ``back`` (regular detail) or ``next`` (review
        detail) parameter and is only honoured when the return path is the
        sample list or gallery route of that scope; anything else falls back
        to the published scope. Anonymous visitors always get published links
        and the review scope is only honoured for moderators.
        """
        user = self.request.user
        if not user.is_authenticated:
            return "published"
        return_url = self.request.GET.get("back") or self.request.GET.get("next", "")
        if not return_url or not url_has_allowed_host_and_scheme(
            return_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return "published"
        parts = urlsplit(return_url)
        scope = dict(parse_qsl(parts.query)).get("scope")
        scoped_paths = {
            "private": {reverse("sample-list-owned"), reverse("sample-gallery-owned")},
            "review": {reverse("sample-list-review"), reverse("sample-gallery-review")},
        }
        if parts.path not in scoped_paths.get(scope, ()):
            return "published"
        if scope == "review" and not user_is_moderator_for_model(user, Sample):
            return "published"
        return scope

    def _build_v2_context(
        self,
        compositions,
        component_measurements,
        property_values,
        sample_policy,
    ):
        """Extra context exclusively for the v2 prototype layout."""
        default_group_id = MaterialComponentGroup.objects.default().pk
        display_compositions = [
            composition
            for composition in compositions
            if composition["group"] != default_group_id
        ]
        group_anchors = self._build_group_anchors(display_compositions)
        grouped_measurements = self._group_measurements_by_group_id(
            component_measurements
        )
        primary_source = self.object.sources.first()
        sample_authors = self.object.visible_ordered_authors(self.request.user)
        review_timeline = self._build_review_timeline()
        related = self._build_related_samples(limit=8)

        edit_requested = self.request.GET.get("mode", "").lower() == "edit"
        edit_mode_enabled = edit_requested and any(
            sample_policy[key]
            for key in (
                "can_manage_samples",
                "can_edit",
                "can_add_property",
            )
        )
        maintenance_sections = (
            [
                {
                    "key": key,
                    "label": section["label"],
                    "url": f"{self.object.update_url}?section={key}",
                    "summary_template": "materials/includes/sample_section_summary.html",
                    "material_links": [],
                }
                for key, section in SAMPLE_SECTIONS.items()
                if sample_policy[section.get("policy", "can_edit")]
            ]
            if edit_mode_enabled
            else []
        )
        return {
            "maintenance_sections": maintenance_sections,
            "display_compositions": display_compositions,
            "group_anchors": group_anchors,
            "grouped_measurements": grouped_measurements,
            "charts": self._build_composition_charts(display_compositions),
            "primary_source": primary_source,
            "sample_authors": sample_authors,
            "sample_policy": sample_policy,
            "review_timeline": review_timeline,
            "related_samples": related,
            "has_related_samples": bool(related["series"] or related["material"]),
            "edit_mode_enabled": edit_mode_enabled,
            "edit_mode_requested": edit_requested,
        }

    @staticmethod
    def _group_measurements_by_group_id(component_measurements):
        grouped = defaultdict(list)
        for measurement in component_measurements:
            grouped[measurement.group_id].append(measurement)
        return dict(grouped)

    @staticmethod
    def _build_group_anchors(compositions):
        """Return label-only navigation targets for visible composition groups."""
        return [
            {
                "group_id": composition["group"],
                "name": composition["group_name"],
            }
            for composition in compositions
        ]

    def _build_review_timeline(self):
        try:
            actions = (
                ReviewAction.for_object(self.object)
                .select_related("user")
                .order_by("created_at", "id")
            )
        except Exception:
            return []
        timeline = []
        for action in actions:
            timeline.append(
                {
                    "action": action.action,
                    "label": action.get_action_display()
                    if hasattr(action, "get_action_display")
                    else action.action,
                    "user": getattr(action.user, "username", None),
                    "created_at": action.created_at,
                    "comment": getattr(action, "comment", "") or "",
                }
            )
        return timeline

    def _build_related_samples(self, limit=8):
        related = {"series": [], "material": []}
        base_qs = filter_queryset_for_user(Sample.objects.all(), self.request.user)
        if getattr(self.object, "series_id", None):
            series_qs = (
                base_qs.filter(series_id=self.object.series_id)
                .exclude(pk=self.object.pk)
                .select_related("material", "timestep")
                .order_by("timestep__order", "name")[:limit]
            )
            related["series"] = list(series_qs)
        if getattr(self.object, "material_id", None):
            exclude_pks = {self.object.pk, *(s.pk for s in related["series"])}
            material_qs = (
                base_qs.filter(material_id=self.object.material_id)
                .exclude(pk__in=exclude_pks)
                .select_related("series", "timestep")
                .order_by("-lastmodified_at")[:limit]
            )
            related["material"] = list(material_qs)
        return related


class SampleReviewItemDetailView(ReviewItemDetailView):
    """Render sample moderation with the complete v2 sample context."""

    model = Sample
    detail_view_class = SampleDetailView

    def _resolve_base_template(self):
        return "materials/sample_detail_v2.html"


SampleReviewItemDetailView.register_for_model(Sample)


class MaterialCategoryReviewItemDetailView(ReviewItemDetailView):
    model = MaterialCategory
    detail_view_class = MaterialCategoryDetailView


class MaterialReviewItemDetailView(ReviewItemDetailView):
    model = Material
    detail_view_class = MaterialDetailView


class MaterialComponentReviewItemDetailView(ReviewItemDetailView):
    model = MaterialComponent
    detail_view_class = ComponentDetailView


class MaterialComponentGroupReviewItemDetailView(ReviewItemDetailView):
    model = MaterialComponentGroup
    detail_view_class = MaterialComponentGroupDetailView


class MaterialPropertyReviewItemDetailView(ReviewItemDetailView):
    model = MaterialProperty
    detail_view_class = MaterialPropertyDetailView


class AnalyticalMethodReviewItemDetailView(ReviewItemDetailView):
    model = AnalyticalMethod
    detail_view_class = AnalyticalMethodDetailView


class SampleSeriesReviewItemDetailView(ReviewItemDetailView):
    model = SampleSeries
    detail_view_class = SampleSeriesDetailView


class SampleGroupReviewItemDetailView(ReviewItemDetailView):
    model = SampleGroup
    detail_view_class = SampleGroupDetailView


for _model, _review_view in (
    (MaterialCategory, MaterialCategoryReviewItemDetailView),
    (Material, MaterialReviewItemDetailView),
    (MaterialComponent, MaterialComponentReviewItemDetailView),
    (MaterialComponentGroup, MaterialComponentGroupReviewItemDetailView),
    (MaterialProperty, MaterialPropertyReviewItemDetailView),
    (AnalyticalMethod, AnalyticalMethodReviewItemDetailView),
    (SampleSeries, SampleSeriesReviewItemDetailView),
    (SampleGroup, SampleGroupReviewItemDetailView),
):
    _review_view.register_for_model(_model)


class SampleUpdateView(WorkspaceSectionUpdateMixin, UserCreatedObjectUpdateView):
    """Update a Sample one metadata section at a time."""

    model = Sample
    form_class = SampleMaintenanceForm
    template_name = "materials/sample_form.html"
    section_registry = SAMPLE_SECTIONS
    section_formset_class = SampleSectionFormSet
    object_label = "sample"
    section_form_template = "materials/includes/sample_section_form.html"
    section_summary_template = "materials/includes/sample_section_summary.html"

    def test_func(self):
        if not self.request.user.is_authenticated:
            return False
        policy = get_object_policy(
            self.request.user, self.get_object(), request=self.request
        )
        return bool(policy.get(self.section.get("policy", "can_edit"), False))

    def get_section_summary_context(self):
        return {
            **super().get_section_summary_context(),
            "sample_authors": self.object.visible_ordered_authors(self.request.user),
        }


class SampleModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Sample


# ----------- Sample Utilities -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Sample


class PublishedSampleAutoCompleteView(SampleAutocompleteView):
    def get_queryset(self):
        return super().get_queryset().filter(publication_status="published")


class UserOwnedSampleAutoCompleteView(SampleAutocompleteView):
    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)


class EditableSampleAutoCompleteView(EditableAutocompleteMixin, SampleAutocompleteView):
    pass


class SampleAddCompositionView(SampleBoundCreateMixin, UserCreatedObjectCreateView):
    form_class = SampleAddCompositionForm
    sample_url_kwarg = "pk"

    def get_initial(self):
        return {"sample": self.sample}


class SampleAddPropertyView(SampleBoundCreateMixin, UserCreatedObjectCreateView):
    form_class = MaterialPropertyValueModelForm
    permission_required = "materials.add_materialpropertyvalue"
    sample_url_kwarg = "pk"


class SampleModalAddPropertyView(
    SampleBoundCreateMixin, UserCreatedObjectModalCreateView
):
    form_class = MaterialPropertyValueModalModelForm
    permission_required = "materials.add_materialpropertyvalue"
    sample_url_kwarg = "pk"


class SampleCreateDuplicateView(DuplicateFormContextMixin, UserCreatedObjectUpdateView):
    model = Sample
    form_class = SampleMaintenanceForm
    template_name = "materials/sample_form.html"
    object = None
    object_policy_action = "duplicate"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        initial["name"] = f"{self.object.name} (copy)"
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_object().get_absolute_url()
        return context

    def form_valid(self, form):
        # The advisory ``new_version`` decision ran in test_func; here the
        # source row is locked and both the duplicate eligibility and the
        # new root's create capability are re-decided inside the write
        # boundary before ``duplicate()`` persists the whole tree.
        with transaction.atomic():
            source = Sample._base_manager.select_for_update().get(pk=self.object.pk)
            actor = authorize_create(self.request.user, Sample)
            decision = decide(actor, "new_version", source)
            if not decision.allowed:
                raise PermissionDenied(decision.reason)
            validate_references(actor, form.cleaned_data)
            self.object = source.duplicate(
                creator=actor,
                datetime_precision=form.instance.datetime_precision,
                **form.cleaned_data,
            )
            self.new_object = self.object
            record_creation(actor, self.object)
            for child in (
                *self.object.property_values.all(),
                *self.object.component_measurements.all(),
            ):
                record_creation(actor, child)
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return self.new_object.get_absolute_url()


# ----------- Composition CRUD -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------

# Not List view because compositions only make sense in the context of their materials


class SampleRelationMutationPermissionMixin:
    def form_valid(self, form):
        sample = form.cleaned_data["sample"]
        instance = form.instance
        stored = None
        if instance.pk is not None:
            # Form validation already copied the posted parent onto the
            # in-memory instance; the stored row still knows the source
            # parent that reparenting must re-check.
            stored = instance.__class__._base_manager.filter(pk=instance.pk).first()
        if not can_add_data_to_sample(
            self.request.user,
            form._meta.model,
            sample,
            stored.sample_id if stored is not None else None,
            obj=stored if stored is not None else instance,
        ):
            raise PermissionDenied("You cannot add data to this sample.")
        return super().form_valid(form)


class CompositionCreateView(
    SampleRelationMutationPermissionMixin, UserCreatedObjectCreateView
):
    form_class = CompositionModelForm
    permission_required = "materials.add_composition"


class CompositionModalCreateView(
    SampleRelationMutationPermissionMixin, UserCreatedObjectModalCreateView
):
    form_class = CompositionModalModelForm
    permission_required = "materials.add_composition"


class CompositionDetailView(UserCreatedObjectDetailView):
    model = Composition

    def get(self, request, *args, **kwargs):
        # Redirect to the detail page of the sample that the composition belongs to
        composition = get_object_or_404(Composition, id=kwargs.get("pk"))
        return HttpResponseRedirect(composition.sample.get_absolute_url())


class CompositionModalDetailView(UserCreatedObjectModalDetailView):
    model = Composition


class CompositionUpdateView(
    SampleRelationMutationPermissionMixin, UserCreatedObjectUpdateView
):
    model = Composition
    form_class = CompositionModelForm


class CompositionModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Composition

    def get_success_url(self):
        next_url = self.get_next_url()
        if next_url:
            return next_url
        return reverse("sample-detail", kwargs={"pk": self.object.sample.pk})


# ----------- Composition utilities ------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CompositionOrderUpView(UserOwnsObjectMixin, SingleObjectMixin, RedirectView):
    # State-changing GET is retained intentionally; HTTP-method hardening
    # (POST + CSRF) is tracked as a separate concern.
    model = Composition
    object = None

    def get_redirect_url(self, *args, **kwargs):
        next_url = get_safe_next_url(self.request)
        if next_url:
            return next_url
        return reverse("sample-detail", kwargs={"pk": self.object.sample.pk})

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        # Composition is an owned child of the sample; reordering edits
        # sibling rows, so the governed boundary wraps the sample root and
        # its snapshot captures both changed compositions.
        with content_mutation(request.user, self.object.sample, action="edit"):
            self.object.order_up()
        return super().get(request, *args, **kwargs)


class CompositionOrderDownView(UserOwnsObjectMixin, SingleObjectMixin, RedirectView):
    # State-changing GET is retained intentionally; HTTP-method hardening
    # (POST + CSRF) is tracked as a separate concern.
    model = Composition
    object = None

    def get_redirect_url(self, *args, **kwargs):
        next_url = get_safe_next_url(self.request)
        if next_url:
            return next_url
        return reverse("sample-detail", kwargs={"pk": self.object.sample.pk})

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        with content_mutation(request.user, self.object.sample, action="edit"):
            self.object.order_down()
        return super().get(request, *args, **kwargs)


def ensure_derived_composition_settings(sample, owner):
    composition_settings_by_group = {}
    for composition in sample.compositions.order_by("order", "id"):
        composition_settings_by_group.setdefault(composition.group_id, composition)

    other_component = MaterialComponent.objects.other()
    groups = {}
    bases_by_group = defaultdict(set)
    for measurement in sample.component_measurements.select_related(
        "group", "component"
    ).order_by("group__name", "group_id", "id"):
        if measurement.group_id in composition_settings_by_group:
            continue
        groups.setdefault(measurement.group_id, measurement.group)
        if measurement.excluded_from_normalization:
            continue
        if (
            measurement.component_id != other_component.pk
            and not measurement.component.is_aggregate
        ):
            bases_by_group[measurement.group_id].add(measurement.basis_component_id)

    default_component = MaterialComponent.objects.default()
    for group_id, group in groups.items():
        bases = bases_by_group[group_id]
        fractions_of_id = (
            next(iter(bases)) if len(bases) == 1 and None not in bases else None
        )
        composition_settings_by_group[group_id] = Composition.objects.create(
            owner=owner,
            sample=sample,
            group=group,
            fractions_of_id=fractions_of_id or default_component.pk,
        )

    return composition_settings_by_group


class _DerivedCompositionOrderView(
    LoginRequiredMixin, UserPassesTestMixin, RedirectView
):
    sample = None
    group = None

    def get_sample(self):
        if self.sample is None:
            self.sample = get_object_or_404(Sample, pk=self.kwargs["sample_pk"])
        return self.sample

    def get_group(self):
        if self.group is None:
            self.group = get_object_or_404(
                MaterialComponentGroup, pk=self.kwargs["group_pk"]
            )
        return self.group

    def test_func(self):
        # The handlers create and reorder Composition rows on the sample —
        # an owned-child mutation gated by parent edit, not a presentation
        # affordance.
        return can_add_data_to_sample(
            self.request.user, Composition, self.get_sample(), None
        )

    def get_redirect_url(self, *args, **kwargs):
        next_url = get_safe_next_url(self.request)
        if next_url:
            return next_url
        return reverse("sample-detail", kwargs={"pk": self.get_sample().pk})


class DerivedCompositionOrderUpView(_DerivedCompositionOrderView):
    def get(self, request, *args, **kwargs):
        # State-changing GET is retained intentionally; HTTP-method
        # hardening (POST + CSRF) is tracked as a separate concern. The
        # settings bootstrap creates owned Composition children and the
        # reorder edits sibling rows — both inside one governed mutation
        # on the sample root so creation authorization, revision bump,
        # and audit apply.
        sample = self.get_sample()
        group = self.get_group()
        with content_mutation(request.user, sample, action="edit") as locked_sample:
            actor = authorize_create(request.user, Composition, parent=locked_sample)
            composition_settings_by_group = ensure_derived_composition_settings(
                locked_sample, actor
            )
            composition_settings_by_group[group.pk].order_up()
        return super().get(request, *args, **kwargs)


class DerivedCompositionOrderDownView(_DerivedCompositionOrderView):
    def get(self, request, *args, **kwargs):
        sample = self.get_sample()
        group = self.get_group()
        with content_mutation(request.user, sample, action="edit") as locked_sample:
            actor = authorize_create(request.user, Composition, parent=locked_sample)
            composition_settings_by_group = ensure_derived_composition_settings(
                locked_sample, actor
            )
            composition_settings_by_group[group.pk].order_down()
        return super().get(request, *args, **kwargs)


# ----------- Materials/Components/Groups Relation -----------------------------------------------------------------


class AddCompositionView(
    UserPassesTestMixin,
    NextOrSuccessUrlMixin,
    BSModalUpdateView,
):
    model = SampleSeries
    form_class = AddCompositionModalForm
    template_name = "modal_form.html"
    success_message = "Composition successfully added."
    policy_enforced = True

    def test_func(self):
        """Advisory object check: the operation attaches a composition child
        to every sample of the series, so the actor must pass the per-sample
        attach decision for each of them. ``form_valid`` re-decides inside
        the authorized create boundary under row locks.
        """
        try:
            series = self.get_object()
        except Http404:
            raise
        except Exception:
            return False
        return all(
            can_add_data_to_sample(self.request.user, Composition, sample, None)
            for sample in series.samples.all()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "form_title": "Select a component group to add",
                "submit_button_text": "Add",
            }
        )
        return context

    def form_valid(self, form):
        series = self.get_object()
        with transaction.atomic():
            for sample in series.samples.order_by("pk"):
                with content_mutation(
                    self.request.user, sample, action="edit"
                ) as locked_sample:
                    actor = authorize_create(
                        self.request.user, Composition, parent=locked_sample
                    )
                    validate_references(actor, form.cleaned_data)
                    Composition.objects.create(
                        owner=actor,
                        group=form.cleaned_data["group"],
                        sample=locked_sample,
                        fractions_of=form.cleaned_data["fractions_of"],
                    )
        return HttpResponseRedirect(self.get_success_url())


# For removal of component groups use CompositionModalDeleteView


class AddSeasonalVariationView(
    LoginRequiredMixin, UserPassesTestMixin, NextOrSuccessUrlMixin, BSModalFormView
):
    form_class = AddSeasonalVariationForm
    template_name = "modal_form.html"

    def get_object(self):
        # Seasonal distributions live on the series; standalone samples 404.
        return get_object_or_404(
            Composition, pk=self.kwargs.get("pk"), sample__series__isnull=False
        )

    def test_func(self):
        """Advisory write gate mirroring the governed boundary in
        ``form_valid``.

        Adding a seasonal distribution edits the owning ``SampleSeries``
        (its ``temporal_distributions`` membership) — a reviewable root of
        its own — and creates one ``Sample`` root per timestep, so the
        series edit decision is the gate; ``form_valid`` re-decides inside
        the authorized mutation boundary under row locks.
        """
        try:
            composition = self.get_object()
        except Http404:
            raise
        except Exception:
            return False
        return decide(self.request.user, "edit", composition.sample.series).allowed

    def get_form(self, **kwargs):
        form = super().get_form(**kwargs)
        form.fields["temporal_distribution"].queryset = filter_queryset_for_user(
            TemporalDistribution.objects.all(), self.request.user
        ).exclude(id__in=self.get_object().blocked_distribution_ids)
        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "form_title": "Select a distribution to add",
                "submit_button_text": "Add",
            }
        )
        return context

    def form_valid(self, form):
        composition = self.get_object()
        distribution = form.cleaned_data["temporal_distribution"]
        with transaction.atomic():
            with content_mutation(
                self.request.user, composition.sample.series, action="edit"
            ) as locked_series:
                actor = authorize_create(self.request.user, Sample)
                validate_references(actor, form.cleaned_data)
                if not locked_series.temporal_distributions.filter(
                    pk=distribution.pk
                ).exists():
                    locked_series.temporal_distributions.add(distribution)
                for timestep in distribution.timestep_set.order_by("pk"):
                    sample = Sample.objects.create(
                        owner=actor,
                        material=locked_series.material,
                        series=locked_series,
                        timestep=timestep,
                    )
                    record_creation(actor, sample)
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return self.get_object().get_absolute_url()


class RemoveSeasonalVariationView(LoginRequiredMixin, UserCreatedObjectDetailView):
    template_name = "modal_delete.html"
    model = Composition

    def get_queryset(self):
        # Seasonal distributions live on the series; standalone samples 404.
        return super().get_queryset().filter(sample__series__isnull=False)

    def get_distribution(self):
        return get_object_or_404(
            self.get_object().sample.series.temporal_distributions,
            id=self.kwargs.get("distribution_pk"),
        )

    def _affected_samples(self, series, distribution):
        return series.samples.filter(timestep__distribution=distribution).order_by("pk")

    def test_func(self):
        """Advisory write gate mirroring the governed boundary in ``post``.

        Removing a seasonal distribution edits the owning series and deletes
        the samples bound to the distribution's timesteps — each an
        independent reviewable root — so both decisions must pass.
        """
        try:
            composition = self.get_object()
        except Http404:
            raise
        except Exception:
            return False
        series = composition.sample.series
        user = self.request.user
        if not decide(user, "edit", series).allowed:
            return False
        return all(
            decide(user, "delete", sample).allowed
            for sample in self._affected_samples(series, self.get_distribution())
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "form_title": "Remove seasonal variation",
                "submit_button_text": "Remove",
                "confirmation_message": gettext(
                    "Remove “%(distribution)s” from this composition?"
                )
                % {"distribution": self.get_distribution()},
            }
        )
        return context

    def get_success_url(self):
        return self.get_object().get_absolute_url()

    def post(self, request, *args, **kwargs):
        success_url = self.get_success_url()
        series = self.get_object().sample.series
        distribution = self.get_distribution()
        with transaction.atomic():
            with content_mutation(request.user, series, action="edit") as locked_series:
                for sample in self._affected_samples(locked_series, distribution):
                    with content_mutation(
                        request.user, sample, action="delete"
                    ) as locked_sample:
                        locked_sample.delete()
                if locked_series.temporal_distributions.filter(
                    pk=distribution.pk
                ).exists():
                    locked_series.temporal_distributions.remove(distribution)
        return HttpResponseRedirect(success_url)


# ----------- Sample Export Views --------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleExportView(SingleObjectFileExportView):
    """Export sample measurements to Excel."""

    model = Sample

    def get_task_function(self):
        """Return the Celery task, imported inline to avoid circular imports."""
        from .tasks import export_sample_measurements_to_excel

        return export_sample_measurements_to_excel

    def get_task_kwargs(self, obj):
        return {"user_id": self.request.user.pk}
