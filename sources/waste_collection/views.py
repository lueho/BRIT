import json
import logging
from datetime import date, timedelta
from urllib.parse import urlencode

from celery.result import AsyncResult
from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, IntegerField, Max, Prefetch, Value, When
from django.forms.models import model_to_dict
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.generic import TemplateView

from bibliography.views import (
    SourceCheckUrlView,
    SourceCreateView,
    SourceModalCreateView,
    SourceModalDeleteView,
    SourceModalDetailView,
)
from maps.filters import CatchmentFilterSet
from maps.views import (
    CatchmentCreateView,
    CatchmentDetailView,
    CatchmentUpdateView,
    GeoDataSetPrivateFilteredMapView,
    GeoDataSetPublishedFilteredMapView,
    GeoDataSetReviewFilteredMapView,
    MapMixin,
)
from sources.waste_collection.filters import (
    CollectionFilterSet,
    CollectionFrequencyListFilter,
    CollectionListFilterSet,
    CollectionSystemListFilter,
    CollectorFilter,
    FeeSystemListFilter,
    WasteCategoryListFilter,
    WasteComponentListFilter,
    WasteFlyerFilter,
)
from sources.waste_collection.forms import (
    AggregatedCollectionPropertyValueModelForm,
    CollectionAddPredecessorForm,
    CollectionAddWasteSampleForm,
    CollectionFrequencyModalModelForm,
    CollectionFrequencyModelForm,
    CollectionModelForm,
    CollectionPropertyValueModelForm,
    CollectionRemovePredecessorForm,
    CollectionRemoveWasteSampleForm,
    CollectionSeasonForm,
    CollectionSeasonFormHelper,
    CollectionSeasonFormSet,
    CollectionSystemModalModelForm,
    CollectionSystemModelForm,
    CollectorModalModelForm,
    CollectorModelForm,
    FeeSystemModelForm,
    WasteCategoryModalModelForm,
    WasteCategoryModelForm,
    WasteComponentModalModelForm,
    WasteComponentModelForm,
    WasteFlyerFormSet,
    WasteFlyerFormSetHelper,
    WasteFlyerModalModelForm,
    WasteFlyerModelForm,
    preserve_bibliographic_sources_through_formset,
)
from sources.waste_collection.frequency_service import (
    CollectionFrequencyScheduleService,
)
from sources.waste_collection.geojson import compute_collection_dataset_version
from sources.waste_collection.models import (
    AggregatedCollectionPropertyValue,
    Collection,
    CollectionCatchment,
    CollectionCountOptions,
    CollectionFrequency,
    CollectionPropertyValue,
    CollectionSeason,
    CollectionSystem,
    Collector,
    FeeSystem,
    WasteCategory,
    WasteComponent,
    WasteFlyer,
)
from sources.waste_collection.projection_queries import preferred_measurement_queryset
from sources.waste_collection.tasks import check_wasteflyer_url, check_wasteflyer_urls
from utils.file_export.views import (
    GenericUserCreatedObjectExportView,
    _store_task_id,
)
from utils.forms import M2MInlineFormSetMixin
from utils.object_management.models import ReviewAction
from utils.object_management.permissions import filter_queryset_for_user
from utils.object_management.policy import decide, publication_states_queryset
from utils.object_management.registry import generated_source
from utils.object_management.services import (
    _fresh_actor,
    content_mutation,
    validate_references,
)
from utils.object_management.views import (
    ApproveItemModalView,
    ApproveItemView,
    OwnedObjectModelSelectOptionsView,
    PrivateObjectFilterView,
    PublishedObjectFilterView,
    RejectItemModalView,
    RejectItemView,
    ReviewItemDetailView,
    ReviewObjectFilterView,
    SubmitForReviewModalView,
    SubmitForReviewView,
    UserCreatedObjectAutocompleteView,
    UserCreatedObjectCreateView,
    UserCreatedObjectDetailView,
    UserCreatedObjectModalArchiveView,
    UserCreatedObjectModalCreateView,
    UserCreatedObjectModalDeleteView,
    UserCreatedObjectModalDetailView,
    UserCreatedObjectModalUpdateView,
    UserCreatedObjectUpdateView,
    WithdrawFromReviewModalView,
    WithdrawFromReviewView,
)
from utils.views import BreadcrumbContextMixin, LetterIndexMixin

WASTE_FLYER_CHECK_URL_SESSION_KEY = "wasteflyer_check_url_task_ids"

logger = logging.getLogger(__name__)


def _visible_collection_chain_for_user(collection, user):
    """Return visible collections from the version chain for ``collection``."""

    if not collection or not hasattr(collection, "all_versions"):
        return []

    related_qs = (
        collection.all_versions().select_related("owner").order_by("-valid_from", "-pk")
    )

    try:
        related_qs = filter_queryset_for_user(related_qs, user)
    except Exception:
        logger.exception(
            "Failed to filter visible collection chain for collection_id=%s and user_id=%s",
            getattr(collection, "pk", None),
            getattr(user, "pk", None),
        )
        return []

    return list(related_qs)


def _cpv_collection_chain_context(cpv, user):
    """Return the visible collection chain and back-link target for a CPV."""

    collection = getattr(cpv, "collection", None)
    visible_collections = _visible_collection_chain_for_user(collection, user)
    back_collection = (
        collection
        if collection in visible_collections
        else next(iter(visible_collections), None)
    )
    return {
        "visible_related_collections": visible_collections,
        "back_collection": back_collection,
    }


def _frequency_display_context(frequency):
    if not frequency:
        return None
    frequency_rows = CollectionFrequencyScheduleService.rows_from_frequency(frequency)
    rows = CollectionFrequencyScheduleService.display_rows_from_rows(frequency_rows)
    is_year_round = len(rows) == 1 and rows[0]["segment"] == "All year"
    return {
        "canonical_label": frequency.name,
        "schedule_summary": CollectionFrequencyScheduleService.summary(frequency_rows),
        "rows": rows,
        "is_year_round": is_year_round,
        "summary": rows[0]["standard"] if is_year_round else None,
        "options": rows[0]["options"] if is_year_round else None,
    }


class CollectionExplorerView(BreadcrumbContextMixin, TemplateView):
    template_name = "wastecollection_explorer.html"
    breadcrumb_parent_module_label = "Sources"
    breadcrumb_parent_module_url = reverse_lazy("sources-explorer")
    breadcrumb_module_label = "Waste Collection"
    breadcrumb_page_title = "Waste Collection"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["collection_count"] = Collection.objects.filter(
            publication_status="published"
        ).count()
        context["catchment_count"] = CollectionCatchment.objects.filter(
            publication_status="published"
        ).count()
        context["collector_count"] = Collector.objects.filter(
            publication_status="published"
        ).count()
        context["wastecategory_count"] = WasteCategory.objects.filter(
            publication_status="published"
        ).count()
        context["collectionsystem_count"] = CollectionSystem.objects.filter(
            publication_status="published"
        ).count()
        context["feesystem_count"] = FeeSystem.objects.filter(
            publication_status="published"
        ).count()
        context["frequency_count"] = CollectionFrequency.objects.filter(
            publication_status="published"
        ).count()
        context["wastecomponent_count"] = WasteComponent.objects.filter(
            publication_status="published"
        ).count()
        context["wasteflyer_count"] = WasteFlyer.objects.filter(
            publication_status="published"
        ).count()
        return context


class CollectionDiagramView(TemplateView):
    template_name = "wastecollection_diagram.html"


# ----------- Collector CRUD -------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectorPublishedListView(PublishedObjectFilterView):
    model = Collector
    filterset_class = CollectorFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectorPrivateListView(PrivateObjectFilterView):
    model = Collector
    filterset_class = CollectorFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectorReviewFilterView(ReviewObjectFilterView):
    model = Collector
    filterset_class = CollectorFilter
    explorer_url = reverse_lazy("wastecollection-explorer")

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "review"
        kwargs["data"] = data
        return kwargs


class CollectorCreateView(UserCreatedObjectCreateView):
    form_class = CollectorModelForm
    permission_required = "waste_collection.add_collector"


class CollectorModalCreateView(UserCreatedObjectModalCreateView):
    form_class = CollectorModalModelForm
    permission_required = "waste_collection.add_collector"


class CollectorDetailView(UserCreatedObjectDetailView):
    model = Collector


class CollectorModalDetailView(UserCreatedObjectModalDetailView):
    model = Collector


class CollectorUpdateView(UserCreatedObjectUpdateView):
    model = Collector
    form_class = CollectorModelForm


class CollectorModalUpdateView(UserCreatedObjectModalUpdateView):
    model = Collector
    form_class = CollectorModalModelForm


class CollectorModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Collector
    include_scope_in_redirect = True


# ----------- Collector Utils ------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectorAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Collector


# ----------- Collection System CRUD -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionSystemPublishedListView(PublishedObjectFilterView):
    model = CollectionSystem
    filterset_class = CollectionSystemListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionSystemPrivateListView(PrivateObjectFilterView):
    model = CollectionSystem
    filterset_class = CollectionSystemListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionSystemAutocompleteView(UserCreatedObjectAutocompleteView):
    model = CollectionSystem


class CollectionSystemCreateView(UserCreatedObjectCreateView):
    form_class = CollectionSystemModelForm
    permission_required = "waste_collection.add_collectionsystem"


class CollectionSystemModalCreateView(UserCreatedObjectModalCreateView):
    form_class = CollectionSystemModalModelForm
    permission_required = "waste_collection.add_collectionsystem"


class CollectionSystemDetailView(UserCreatedObjectDetailView):
    model = CollectionSystem


class CollectionSystemModalDetailView(UserCreatedObjectModalDetailView):
    model = CollectionSystem


class CollectionSystemUpdateView(UserCreatedObjectUpdateView):
    model = CollectionSystem
    form_class = CollectionSystemModelForm


class CollectionSystemModalUpdateView(UserCreatedObjectModalUpdateView):
    model = CollectionSystem
    form_class = CollectionSystemModalModelForm


class CollectionSystemModalDeleteView(UserCreatedObjectModalDeleteView):
    model = CollectionSystem


# ----------- Waste Category CRUD --------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class WasteCategoryPublishedListView(PublishedObjectFilterView):
    model = WasteCategory
    filterset_class = WasteCategoryListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class WasteCategoryPrivateListView(PrivateObjectFilterView):
    model = WasteCategory
    filterset_class = WasteCategoryListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class WasteCategoryAutocompleteView(UserCreatedObjectAutocompleteView):
    model = WasteCategory


class WasteCategoryCreateView(UserCreatedObjectCreateView):
    form_class = WasteCategoryModelForm
    permission_required = "waste_collection.add_wastecategory"


class WasteCategoryModalCreateView(UserCreatedObjectModalCreateView):
    form_class = WasteCategoryModalModelForm
    permission_required = "waste_collection.add_wastecategory"


class WasteCategoryDetailView(UserCreatedObjectDetailView):
    model = WasteCategory


class WasteCategoryModalDetailView(UserCreatedObjectModalDetailView):
    model = WasteCategory


class WasteCategoryUpdateView(UserCreatedObjectUpdateView):
    model = WasteCategory
    form_class = WasteCategoryModelForm


class WasteCategoryModalUpdateView(UserCreatedObjectModalUpdateView):
    model = WasteCategory
    form_class = WasteCategoryModalModelForm


class WasteCategoryModalDeleteView(UserCreatedObjectModalDeleteView):
    model = WasteCategory


# ----------- Waste Component CRUD -------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class WasteComponentPublishedListView(PublishedObjectFilterView):
    model = WasteComponent
    filterset_class = WasteComponentListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class WasteComponentPrivateListView(PrivateObjectFilterView):
    model = WasteComponent
    filterset_class = WasteComponentListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class WasteComponentAutocompleteView(UserCreatedObjectAutocompleteView):
    model = WasteComponent


class WasteComponentCreateView(UserCreatedObjectCreateView):
    form_class = WasteComponentModelForm
    permission_required = "waste_collection.add_wastecomponent"


class WasteComponentModalCreateView(UserCreatedObjectModalCreateView):
    form_class = WasteComponentModalModelForm
    permission_required = "waste_collection.add_wastecomponent"


class WasteComponentDetailView(UserCreatedObjectDetailView):
    model = WasteComponent


class WasteComponentModalDetailView(UserCreatedObjectModalDetailView):
    model = WasteComponent


class WasteComponentUpdateView(UserCreatedObjectUpdateView):
    model = WasteComponent
    form_class = WasteComponentModelForm


class WasteComponentModalUpdateView(UserCreatedObjectModalUpdateView):
    model = WasteComponent
    form_class = WasteComponentModalModelForm


class WasteComponentModalDeleteView(UserCreatedObjectModalDeleteView):
    model = WasteComponent


# ----------- Fee System CRUD ------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class FeeSystemPublishedListView(PublishedObjectFilterView):
    model = FeeSystem
    filterset_class = FeeSystemListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class FeeSystemPrivateListView(PrivateObjectFilterView):
    model = FeeSystem
    filterset_class = FeeSystemListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class FeeSystemAutocompleteView(UserCreatedObjectAutocompleteView):
    model = FeeSystem


class FeeSystemCreateView(UserCreatedObjectCreateView):
    form_class = FeeSystemModelForm
    permission_required = "waste_collection.add_feesystem"


class FeeSystemDetailView(UserCreatedObjectDetailView):
    model = FeeSystem


class FeeSystemUpdateView(UserCreatedObjectUpdateView):
    model = FeeSystem
    form_class = FeeSystemModelForm


class FeeSystemModalDeleteView(UserCreatedObjectModalDeleteView):
    model = FeeSystem


# ----------- Waste Collection Flyer CRUD ------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class WasteFlyerPublishedFilterView(PublishedObjectFilterView):
    model = WasteFlyer
    filterset_class = WasteFlyerFilter
    explorer_url = reverse_lazy("wastecollection-explorer")
    ordering = "id"


class WasteFlyerPrivateFilterView(PrivateObjectFilterView):
    model = WasteFlyer
    filterset_class = WasteFlyerFilter
    explorer_url = reverse_lazy("wastecollection-explorer")
    ordering = "id"


class WasteFlyerCreateView(SourceCreateView):
    # The policy model must be WasteFlyer: inheriting ``model = Source``
    # would authorize creates against ``bibliography.add_source`` instead of
    # the declared ``waste_collection.add_wasteflyer``.
    model = WasteFlyer
    form_class = WasteFlyerModelForm
    success_url = reverse_lazy("wasteflyer-list")
    permission_required = "waste_collection.add_wasteflyer"
    # URL-only resolve/create: no author-row editing contract — an existing
    # readable flyer must not gain SourceAuthor rows through this view.
    inlines = []

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["actor"] = self.request.user
        return kwargs

    def form_valid(self, form):
        form.instance.type = "waste_flyer"
        return super().form_valid(form)


class WasteFlyerModalCreateView(SourceModalCreateView):
    form_class = WasteFlyerModalModelForm
    success_url = reverse_lazy("wasteflyer-list")
    permission_required = "waste_collection.add_wasteflyer"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["actor"] = self.request.user
        return kwargs

    def form_valid(self, form):
        form.instance.type = "waste_flyer"
        return super().form_valid(form)


class WasteFlyerDetailView(UserCreatedObjectDetailView):
    model = WasteFlyer


class WasteFlyerModalDetailView(SourceModalDetailView):
    template_name = "modal_waste_flyer_detail.html"
    model = WasteFlyer


# There is no WasteFlyerUpdateView because wasteflyers are not managed separately only through the collections
# they are connected to.


class WasteFlyerModalDeleteView(SourceModalDeleteView):
    success_url = reverse_lazy("wasteflyer-list")


# ----------- Waste Collection Flyer utils -----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class WasteFlyerCheckUrlView(SourceCheckUrlView):
    model = WasteFlyer
    policy_enforced = True

    def get(self, request, *args, **kwargs):
        self.object = get_object_or_404(self.model, pk=kwargs.get("pk"))
        # Central gate: active actor + change_wasteflyer capability + read
        # access on the target. url_valid/url_checked are audit-exempt, so no
        # content boundary is needed — but the decision itself is not.
        if not decide(request.user, "check_url", self.object).allowed:
            raise PermissionDenied

        task = check_wasteflyer_url.delay(self.object.pk)
        _store_task_id(
            request,
            task.task_id,
            session_key=WASTE_FLYER_CHECK_URL_SESSION_KEY,
        )
        response_data = {"task_id": task.task_id}
        return HttpResponse(json.dumps(response_data), content_type="application/json")


class WasteFlyerCheckUrlProgressView(LoginRequiredMixin, View):
    @staticmethod
    def get(request, task_id):
        if task_id not in request.session.get(WASTE_FLYER_CHECK_URL_SESSION_KEY, ()):
            raise Http404
        result = AsyncResult(task_id)
        response_data = {
            "state": result.state,
            "details": result.info,
        }
        return HttpResponse(json.dumps(response_data), content_type="application/json")


class WasteFlyerListCheckUrlsView(PermissionRequiredMixin, View):
    model = WasteFlyer
    filterset_class = WasteFlyerFilter
    permission_required = "waste_collection.change_wasteflyer"
    policy_enforced = True

    @staticmethod
    def get(request, *args, **kwargs):
        params = request.GET.copy()
        params.pop("csrfmiddlewaretoken", None)
        params.pop("page", None)
        task = check_wasteflyer_urls.delay(params, request.user.pk)
        _store_task_id(
            request,
            task.task_id,
            session_key=WASTE_FLYER_CHECK_URL_SESSION_KEY,
        )
        response_data = {"task_id": task.task_id}
        return HttpResponse(json.dumps(response_data), content_type="application/json")


class WasteFlyerListCheckUrlsProgressView(LoginRequiredMixin, View):
    @staticmethod
    def get(request, task_id):
        if task_id not in request.session.get(WASTE_FLYER_CHECK_URL_SESSION_KEY, ()):
            raise Http404
        scheduler_result = AsyncResult(task_id)

        # The scheduler task returns the callback task id. Once available, poll the
        # callback task so UI progress reflects the full batch execution.
        result = scheduler_result
        if scheduler_result.state == "SUCCESS" and isinstance(
            scheduler_result.result, str
        ):
            result = AsyncResult(scheduler_result.result)

        response_data = {
            "state": result.state,
            "details": result.info,
        }
        return HttpResponse(json.dumps(response_data), content_type="application/json")


# ----------- Frequency CRUD -------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class FrequencyPublishedListView(PublishedObjectFilterView):
    model = CollectionFrequency
    filterset_class = CollectionFrequencyListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class FrequencyPrivateListView(PrivateObjectFilterView):
    model = CollectionFrequency
    filterset_class = CollectionFrequencyListFilter
    explorer_url = reverse_lazy("wastecollection-explorer")


class FrequencyScheduleMixin:
    def _whole_year_initial(self):
        season = CollectionSeason.objects.get(
            distribution__name="Months of the year",
            first_timestep__name="January",
            last_timestep__name="December",
        )
        return CollectionFrequencyScheduleService.initial_row(
            season.distribution,
            season.first_timestep,
            season.last_timestep,
        )

    def get_formset_initial(self):
        if getattr(self, "object", None):
            return CollectionFrequencyScheduleService.rows_from_frequency(self.object)
        return [self._whole_year_initial()]

    def get_formset_kwargs(self, **kwargs):
        kwargs["actor"] = self.request.user
        return super().get_formset_kwargs(**kwargs)

    def _apply_schedule_metadata(self, form, formset):
        rows = CollectionFrequencyScheduleService.rows_from_formset(formset)
        frequency_type = CollectionFrequencyScheduleService.frequency_type(rows)
        form.instance.type = frequency_type
        if not form.cleaned_data.get("name"):
            form.instance.name = CollectionFrequencyScheduleService.canonical_name(
                rows, frequency_type
            )
        return rows


class FrequencyCreateView(
    FrequencyScheduleMixin, M2MInlineFormSetMixin, UserCreatedObjectCreateView
):
    form_class = CollectionFrequencyModelForm
    formset_model = CollectionSeason
    formset_class = CollectionSeasonFormSet
    formset_form_class = CollectionSeasonForm
    formset_helper_class = CollectionSeasonFormHelper
    formset_factory_kwargs = {"extra": 0}
    relation_field_name = "seasons"
    permission_required = "waste_collection.add_collectionfrequency"
    template_name = "waste_collection/collectionfrequency_form.html"

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        # Schedule metadata and the season formset write inside the bound
        # create adapter's atomic write: a formset failure rolls the whole
        # create back and owner/status stay boundary-assigned.
        self._apply_schedule_metadata(form, self._formset)
        response = super()._call_super_form_valid(form)
        self._formset.parent_object = self.object
        self._formset.save()
        return response


class FrequencyDetailView(UserCreatedObjectDetailView):
    model = CollectionFrequency


class FrequencyModalDetailView(UserCreatedObjectModalDetailView):
    model = CollectionFrequency


class FrequencyUpdateView(
    FrequencyScheduleMixin, M2MInlineFormSetMixin, UserCreatedObjectUpdateView
):
    model = CollectionFrequency
    form_class = CollectionFrequencyModelForm
    formset_model = CollectionSeason
    formset_class = CollectionSeasonFormSet
    formset_form_class = CollectionSeasonForm
    formset_helper_class = CollectionSeasonFormHelper
    formset_factory_kwargs = {"extra": 0}
    relation_field_name = "seasons"
    template_name = "waste_collection/collectionfrequency_form.html"

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        # Schedule metadata and the season formset write inside the locked
        # update boundary: the freshly locked object is the M2M target so the
        # content snapshot captures schedule changes for revision and audit.
        self._apply_schedule_metadata(form, self._formset)
        response = super()._call_super_form_valid(form)
        self._formset.parent_object = self.object
        self._formset.save()
        return response


class FrequencyModalUpdateView(UserCreatedObjectModalUpdateView):
    model = CollectionFrequency
    form_class = CollectionFrequencyModalModelForm


class FrequencyModalDeleteView(UserCreatedObjectModalDeleteView):
    model = CollectionFrequency


# ----------- Frequency Utils ------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class FrequencyAutocompleteView(UserCreatedObjectAutocompleteView):
    model = CollectionFrequency


# ----------- CollectionPropertyValue CRUD -----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionPropertyValueCreateView(
    M2MInlineFormSetMixin, UserCreatedObjectCreateView
):
    form_class = CollectionPropertyValueModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "sources"
    permission_required = "waste_collection.add_collectionpropertyvalue"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.forms_valid(form, self._formset)
        else:
            return self.forms_invalid(form, self._formset)

    def forms_valid(self, form, formset):
        return self.form_valid(form)

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        # The sources formset writes inside the same atomic create boundary:
        # the persisted object is the M2M target and a formset failure rolls
        # the whole create back.
        preserve_bibliographic_sources_through_formset(self.object, self._formset)
        return response

    def forms_invalid(self, form, formset):
        context = self.get_context_data(form=form, formset=formset)
        return self.render_to_response(context)


class CollectionPropertyValueDetailView(UserCreatedObjectDetailView):
    model = CollectionPropertyValue

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_cpv_collection_chain_context(self.object, self.request.user))
        context["generated_value_source"] = generated_source(self.object)
        return context


class CollectionPropertyValueReviewItemDetailView(ReviewItemDetailView):
    """Review detail view for CPVs with collection-chain context."""

    model = CollectionPropertyValue

    def get_object(self, queryset=None):
        """Fetch the CPV and related objects used by detail/review templates."""
        if hasattr(self, "object") and self.object is not None:
            return self.object

        content_type_id = self.kwargs.get("content_type_id")
        object_id = self.kwargs.get("object_id")

        qs = CollectionPropertyValue.objects.select_related(
            "owner", "property", "unit", "collection"
        ).prefetch_related("sources")

        if content_type_id and object_id:
            obj = get_object_or_404(qs, pk=object_id)
        else:
            obj = get_object_or_404(qs, pk=self.kwargs.get("pk"))

        self.object = obj
        return obj

    def get_review_specific_context(self, context):
        """Add the visible collection chain to CPV review pages."""
        return _cpv_collection_chain_context(self.object, self.request.user)


class CollectionPropertyValueUpdateView(
    M2MInlineFormSetMixin, UserCreatedObjectUpdateView
):
    model = CollectionPropertyValue
    form_class = CollectionPropertyValueModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "sources"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.forms_valid(form, self._formset)
        else:
            return self.forms_invalid(form, self._formset)

    def forms_valid(self, form, formset):
        """Declare the canonical chain anchor as the parent up front.

        A posted non-anchor collection resolves to its chain anchor, so the
        bound update treats the move as an authorized reassignment
        (``proposed_parent``/``decide_reassign``) instead of a silent field
        overwrite inside the boundary.
        """
        instance = form.instance
        anchor = instance.collection.version_anchor if instance.collection else None
        if anchor and instance.collection_id != anchor.pk:
            form.cleaned_data["collection"] = anchor
            if "collection" not in form.changed_data:
                form.changed_data.append("collection")
        return self.form_valid(form)

    def _call_super_form_valid(self, form):
        # The bound update re-cleans the raw posted parent; re-anchor the
        # locked instance to the parent the reassignment authorized before
        # the row and its sources formset are persisted in the same write.
        posted_collection = form.cleaned_data.get("collection")
        anchor = posted_collection.version_anchor if posted_collection else None
        if anchor is not None:
            form.instance.collection = anchor
        response = super()._call_super_form_valid(form)
        preserve_bibliographic_sources_through_formset(self.object, self._formset)
        return response

    def forms_invalid(self, form, formset):
        return self.render_to_response(
            self.get_context_data(form=form, formset=formset)
        )


class CollectionPropertyValueModalDeleteView(UserCreatedObjectModalDeleteView):
    model = CollectionPropertyValue

    @transaction.atomic
    def form_valid(self, form):
        # Ensure we delete the anchor record for the same (property, unit, year)
        # when the user deletes a CPV on a non-anchor collection. The anchor
        # twin is a different governed record: its deletion runs through its
        # own delete boundary (decide + lock + audit) before the primary
        # delete proceeds, so a denied twin removes nothing.
        self.object = self.get_object()
        anchor = self.object.collection.version_anchor
        anchor_value = None
        if anchor and self.object.collection_id != anchor.pk:
            try:
                anchor_value = CollectionPropertyValue.objects.get(
                    collection=anchor,
                    property=self.object.property,
                    unit=self.object.unit,
                    year=self.object.year,
                )
            except CollectionPropertyValue.DoesNotExist:
                anchor_value = None

        # Delete anchor first if it is distinct from the current object.
        # The shared method-level transaction keeps the twin's governed
        # delete and the primary delete atomic: a primary failure rolls
        # back the twin's already-audited removal too.
        if anchor_value and anchor_value.pk != self.object.pk:
            with content_mutation(
                self.request.user, anchor_value, action="delete"
            ) as locked_twin:
                locked_twin.delete()

        return super().form_valid(form)

    def get_success_url(self):
        anchor = self.object.collection.version_anchor
        target = anchor.pk if anchor else self.object.collection.pk
        return reverse("collection-detail", kwargs={"pk": target})


# ----------- AggregatedCollectionPropertyValue CRUD -------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class AggregatedCollectionPropertyValueCreateView(
    M2MInlineFormSetMixin, UserCreatedObjectCreateView
):
    template_name = "waste_collection/collectionpropertyvalue_form.html"
    form_class = AggregatedCollectionPropertyValueModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "sources"
    permission_required = "waste_collection.add_aggregatedcollectionpropertyvalue"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        self._formset = self.get_formset()

        # Legacy callers post no flyer formset management data at all; the
        # formset only participates when it was actually submitted.
        formset_ok = "form-TOTAL_FORMS" not in request.POST or self._formset.is_valid()
        if form.is_valid() and formset_ok:
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        # Same compound-write contract as the per-collection sibling: the
        # sources formset persists inside the bound create's atomic write.
        if "form-TOTAL_FORMS" in self.request.POST:
            preserve_bibliographic_sources_through_formset(self.object, self._formset)
        return response


class AggregatedCollectionPropertyValueDetailView(UserCreatedObjectDetailView):
    model = AggregatedCollectionPropertyValue

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["generated_value_source"] = generated_source(self.object)
        return context


class AggregatedCollectionPropertyValueUpdateView(
    M2MInlineFormSetMixin, UserCreatedObjectUpdateView
):
    template_name = "waste_collection/collectionpropertyvalue_form.html"
    model = AggregatedCollectionPropertyValue
    form_class = AggregatedCollectionPropertyValueModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "sources"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.form_valid(form)
        else:
            return self.render_to_response(
                self.get_context_data(form=form, formset=self._formset)
            )

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        # The sources formset writes inside the locked update boundary so the
        # revision and audit event cover the whole compound change.
        preserve_bibliographic_sources_through_formset(self.object, self._formset)
        return response


class AggregatedCollectionPropertyValueModalDeleteView(
    UserCreatedObjectModalDeleteView
):
    model = AggregatedCollectionPropertyValue

    def get_success_url(self):
        related_ids = list(self.object.collections.values_list("id", flat=True))
        base_url = reverse("collection-list")
        query_string = urlencode([("id", rid) for rid in related_ids])
        return f"{base_url}?{query_string}"


# ----------- CollectionCatchment CRUD ---------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionCatchmentPublishedFilterView(PublishedObjectFilterView):
    model = CollectionCatchment
    filterset_class = CatchmentFilterSet
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionCatchmentPrivateFilterView(PrivateObjectFilterView):
    model = CollectionCatchment
    filterset_class = CatchmentFilterSet
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionCatchmentCreateView(CatchmentCreateView):
    permission_required = "waste_collection.add_collectioncatchment"


class CollectionCatchmentDetailView(CatchmentDetailView):
    model = CollectionCatchment

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        try:
            visible_collections = list(
                filter_queryset_for_user(self.object.downstream_collections, user)
            )
        except Exception:
            visible_collections = []

        status_key_map = {
            Collection.STATUS_PUBLISHED: "published",
            Collection.STATUS_REVIEW: "review",
            Collection.STATUS_PRIVATE: "private",
            Collection.STATUS_DECLINED: "declined",
            Collection.STATUS_ARCHIVED: "archived",
        }
        grouped = {key: [] for key in status_key_map.values()}

        for collection in visible_collections:
            key = status_key_map.get(collection.publication_status)
            if key:
                grouped[key].append(collection)

        context.update(
            {
                "downstream_published_collections": grouped["published"],
                "downstream_review_collections": grouped["review"],
                "downstream_private_collections": grouped["private"],
                "downstream_declined_collections": grouped["declined"],
                "downstream_archived_collections": grouped["archived"],
            }
        )
        return context


class CollectionCatchmentUpdateView(CatchmentUpdateView):
    def get_success_url(self):
        return reverse("collectioncatchment-detail", kwargs={"pk": self.object.pk})


class CollectionCatchmentModalDeleteView(UserCreatedObjectModalDeleteView):
    model = CollectionCatchment

    def get_success_url(self):
        if self.object.publication_status == "published":
            return f"{reverse('collectioncatchment-list')}?scope=published"
        elif self.object.publication_status == "private":
            return f"{reverse('collectioncatchment-list-owned')}?scope=private"


# ----------- CollectionCatchment Utils -------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionCatchmentAutocompleteView(UserCreatedObjectAutocompleteView):
    model = CollectionCatchment
    geodataset_model_name = "WasteCollection"


# ----------- Collection CRUD ------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionListMixin(LetterIndexMixin):
    """Mixin providing optimized queryset for Collection list views."""

    ordering = ("name", "id")

    def get_queryset(self):
        """Optimize queries by prefetching related sources and flyers."""
        return (
            super()
            .get_queryset()
            .select_related(
                "catchment__region",
                "waste_category",
                "collector",
                "collection_system",
            )
        )


class CollectionPublishedListView(CollectionListMixin, PublishedObjectFilterView):
    model = Collection
    filterset_class = CollectionListFilterSet
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionPrivateListView(CollectionListMixin, PrivateObjectFilterView):
    model = Collection
    filterset_class = CollectionListFilterSet
    explorer_url = reverse_lazy("wastecollection-explorer")


class CollectionReviewListView(CollectionListMixin, ReviewObjectFilterView):
    model = Collection


class CollectionCreateView(M2MInlineFormSetMixin, UserCreatedObjectCreateView):
    model = Collection
    form_class = CollectionModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "flyers"
    permission_required = "waste_collection.add_collection"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def get_initial(self):
        initial = super().get_initial()
        if "region_id" in self.request.GET:
            try:
                initial["catchment"] = CollectionCatchment.objects.get(
                    id=self.request.GET.get("region_id")
                )
            except (CollectionCatchment.DoesNotExist, ValueError):
                pass
        if "collector" in self.request.GET:
            try:
                initial["collector"] = Collector.objects.get(
                    id=self.request.GET.get("collector")
                )
            except (Collector.DoesNotExist, ValueError):
                pass
        initial["valid_from"] = date.today()
        return initial

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        # The flyer formset writes inside the same atomic create boundary:
        # the persisted object is the M2M target and a formset failure
        # rolls the whole create back.
        self._formset.parent_object = self.object
        self._formset.save()
        return response


class CollectionCopyView(CollectionCreateView):
    """
    View for duplicating an existing Collection. Copies all relevant fields and resets instance for new object creation.
    """

    policy_enforced = True
    model = Collection
    policy_source_action = "duplicate"

    def has_permission(self):
        if not super().has_permission():
            return False
        try:
            source = self.get_object()
        except Exception:
            return False
        return decide(self.request.user, self.policy_source_action, source).allowed

    def get_initial(self):
        """
        Returns initial data for the duplicate form, including all relevant fields from the original collection.
        """
        initial = model_to_dict(self.object)
        waste_category = self.object.effective_waste_category
        initial.update(
            {
                "waste_category": waste_category.id if waste_category else None,
                "allowed_materials": [
                    mat.id for mat in self.object.effective_allowed_materials
                ],
                "forbidden_materials": [
                    mat.id for mat in self.object.effective_forbidden_materials
                ],
            }
        )
        self.object = None
        return initial

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.render_to_response(self.get_context_data())

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return super().post(request, *args, **kwargs)


class CollectionCreateNewVersionView(CollectionCopyView):
    """
    View for creating a new version of a Collection. Inherits duplication logic and sets predecessor.
    """

    predecessor = None
    policy_source_action = "new_version"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        predecessor = self.predecessor or getattr(self, "object", None)
        if predecessor is not None:
            kwargs["predecessor"] = predecessor
        return kwargs

    def get_initial(self):
        """
        Returns initial data for the new version form, including all relevant fields from the original collection.
        """
        initial = model_to_dict(self.object)
        waste_category = self.object.effective_waste_category
        initial.update(
            {
                "waste_category": waste_category.id if waste_category else None,
                "allowed_materials": [
                    mat.id for mat in self.object.effective_allowed_materials
                ],
                "forbidden_materials": [
                    mat.id for mat in self.object.effective_forbidden_materials
                ],
            }
        )
        if self.object.valid_until:
            initial["valid_from"] = self.object.valid_until + timedelta(days=1)
        else:
            initial["valid_from"] = None
        self.predecessor = self.object
        self.object = None
        return initial

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            self.predecessor = self.get_object()
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        self.object.add_predecessor(self.predecessor)
        return response


class CollectionDetailView(MapMixin, UserCreatedObjectDetailView):
    model = Collection
    features_layer_api_basename = "api-waste-collection"
    map_title = "Collection"

    def get_queryset(self):
        """Optimize queries by prefetching related sources and flyers."""
        return (
            super()
            .get_queryset()
            .select_related(
                "owner",
                "catchment",
                "collector",
                "collection_system",
                "waste_category",
                "frequency",
                "fee_system",
            )
            .prefetch_related(
                "sources",
                "flyers",
                "predecessors",
                "successors",
                "allowed_materials",
                "forbidden_materials",
                "samples",
                "frequency__collectioncountoptions_set",
            )
        )

    def get_override_params(self):
        params = super().get_override_params()
        # Always load the features layer for the current object on detail pages
        params["load_features"] = True
        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        # Add chain-aware property values visible to the current user
        cpvs = self.object.collectionpropertyvalues_for_display(user=user)
        agg_cpvs = self.object.aggregatedcollectionpropertyvalues_for_display(user=user)

        # On published collections, show only published property values to maintain
        # public consistency, UNLESS the viewer is the collection owner
        is_owner = (
            hasattr(self.object, "owner")
            and hasattr(user, "id")
            and self.object.owner_id == user.id
        )
        if (
            self.object.publication_status == "published"
            and not is_owner
            and not getattr(user, "is_authenticated", False)
        ):
            cpvs = [
                v for v in cpvs if getattr(v, "publication_status", None) == "published"
            ]
            agg_cpvs = [
                v
                for v in agg_cpvs
                if getattr(v, "publication_status", None) == "published"
            ]

        context["collection_property_values"] = cpvs
        context["aggregated_collection_property_values"] = agg_cpvs

        context["allowed_materials"] = list(self.object.effective_allowed_materials)
        context["forbidden_materials"] = list(self.object.effective_forbidden_materials)
        context["samples"] = list(self.object.samples.all())
        context["frequency_display"] = _frequency_display_context(self.object.frequency)

        # Collect all sources from collection, flyers, CPVs, and ACPVs
        all_sources = set()

        # Sources directly on the collection
        for source in self.object.sources.all():
            all_sources.add(source)

        # Flyers are also sources (WasteFlyer is a proxy of Source)
        for flyer in self.object.flyers.all():
            all_sources.add(flyer)

        # Sources from collection property values
        for cpv in cpvs:
            for source in cpv.sources.all():
                all_sources.add(source)

        # Sources from aggregated collection property values
        for acpv in agg_cpvs:
            for source in acpv.sources.all():
                all_sources.add(source)

        # Sort sources by abbreviation for consistent display
        context["all_sources"] = sorted(all_sources, key=lambda s: s.abbreviation)

        # Filter version chain links (predecessors/successors) by user visibility
        try:
            context["visible_successors"] = filter_queryset_for_user(
                self.object.successors.all(), user
            )
        except Exception:
            context["visible_successors"] = self.object.successors.none()

        predecessors_qs = (
            self.object.predecessors.all()
            .select_related("owner")
            .order_by("-lastmodified_at", "-pk")
        )
        try:
            context["visible_predecessors"] = filter_queryset_for_user(
                predecessors_qs, user
            )
        except Exception:
            context["visible_predecessors"] = self.object.predecessors.none()

        return context


class CollectionModalDetailView(UserCreatedObjectModalDetailView):
    model = Collection

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["allowed_materials"] = list(self.object.effective_allowed_materials)
        context["forbidden_materials"] = list(self.object.effective_forbidden_materials)
        return context


class CollectionReviewActionCascadeMixin:
    """
    Cascade review actions from Collections to related property values.

    When a Collection's review state changes (submit, withdraw, reject, approve),
    this mixin cascades the action to CollectionPropertyValues and
    AggregatedCollectionPropertyValues across the entire version chain.
    """

    def post_action_hook(self, request, previous_status=None):
        """Delegate to the base hook (model cascade is handled centrally)."""
        super().post_action_hook(request, previous_status)


class CollectionReviewItemDetailView(ReviewItemDetailView):
    """
    Collection-specific review detail view with property value preview.

    Extends the base review view to show collection property values and
    aggregated property values with review-aware deduplication logic.

    Routing note:
    - Requests still enter through the generic
      `object_management:review_item_detail` URL (base `ReviewItemDetailView`).
    - The base view delegates at runtime to this class when the resolved object
      model is `Collection` and this class has been registered via
      `register_for_model(Collection)`.
    """

    model = Collection

    def get_object(self, queryset=None):
        """Fetch the Collection with all related objects prefetched to minimize queries."""
        if hasattr(self, "object") and self.object is not None:
            return self.object

        content_type_id = self.kwargs.get("content_type_id")
        object_id = self.kwargs.get("object_id")

        qs = Collection.objects.select_related(
            "owner",
            "catchment",
            "collector",
            "collection_system",
            "waste_category",
            "frequency",
            "fee_system",
        ).prefetch_related(
            "sources",
            "flyers",
            "samples",
            "predecessors",
            "successors",
            "allowed_materials",
            "forbidden_materials",
            Prefetch(
                "frequency__collectioncountoptions_set",
                queryset=CollectionCountOptions.objects.select_related(
                    "season", "season__first_timestep", "season__last_timestep"
                ),
            ),
        )

        if content_type_id and object_id:
            obj = get_object_or_404(qs, pk=object_id)
        else:
            obj = get_object_or_404(qs, pk=self.kwargs.get("pk"))

        self.object = obj
        return obj

    def _get_review_materials(self, relation_name):
        materials = list(getattr(self.object, relation_name).all())
        if materials:
            return materials

        fallback_versions = (
            self.object.all_versions()
            .exclude(pk=self.object.pk)
            .filter(valid_from__lte=self.object.valid_from)
            .prefetch_related(relation_name)
            .order_by("-valid_from", "-pk")
        )

        for version in fallback_versions:
            version_materials = list(getattr(version, relation_name).all())
            if version_materials:
                return version_materials

        return materials

    def get_review_specific_context(self, context):
        """Add collection property values for review preview."""
        obj = self.object
        review_context = {}
        actor = getattr(self.request, "user", None)

        # For review preview, show CPVs with status in {published, review},
        # preferring review over published for the same (property, unit, year) key
        try:
            if hasattr(obj, "all_versions") and hasattr(
                obj, "_deduplicate_property_values"
            ):
                cpv_qs = preferred_measurement_queryset(
                    publication_states_queryset(
                        actor,
                        CollectionPropertyValue.objects.filter(
                            collection__in=obj.all_versions(),
                        ),
                        ["published", "review"],
                    )
                )
                cpv_qs = cpv_qs.select_related(
                    "property", "unit", "collection", "owner"
                ).prefetch_related("sources")
                review_ids = publication_states_queryset(
                    actor, cpv_qs, ["review"]
                ).values("pk")

                # Order by property/unit/year, then prefer review (0) over published (1)
                cpv_qs = cpv_qs.annotate(
                    review_order=Case(
                        When(pk__in=review_ids, then=Value(0)),
                        default=Value(1),
                        output_field=IntegerField(),
                    )
                ).order_by(
                    "property__name",
                    "unit__name",
                    "year",
                    "review_order",
                    "-collection__valid_from",
                    "-collection__pk",
                    "pk",
                )

                review_context["collection_property_values"] = (
                    obj._deduplicate_property_values(cpv_qs)
                )
        except Exception:
            pass

        # Same logic for aggregated property values
        try:
            if hasattr(obj, "all_versions"):
                agg_qs = publication_states_queryset(
                    actor,
                    AggregatedCollectionPropertyValue.objects.filter(
                        collections__in=obj.all_versions()
                    ),
                    ["published", "review"],
                )
                agg_qs = (
                    agg_qs.select_related("property", "unit", "owner")
                    .prefetch_related("collections", "sources")
                    .distinct()
                )

                agg_qs = agg_qs.annotate(
                    review_order=Case(
                        When(publication_status="review", then=Value(0)),
                        default=Value(1),
                        output_field=IntegerField(),
                    )
                ).order_by(
                    "property__name",
                    "unit__name",
                    "year",
                    "review_order",
                    "-created_at",
                    "-pk",
                )

                # Deduplicate aggregated values by (property, unit, year)
                seen = set()
                agg_values = []
                for val in agg_qs:
                    key = (val.property_id, val.unit_id, val.year)
                    if key not in seen:
                        seen.add(key)
                        agg_values.append(val)

                review_context["aggregated_collection_property_values"] = agg_values
        except Exception:
            pass

        # Collect all sources from collection, flyers, CPVs, and ACPVs
        try:
            all_sources = set()

            # Sources directly on the collection
            for source in obj.sources.all():
                all_sources.add(source)

            # Flyers are also sources (WasteFlyer is a proxy of Source)
            for flyer in obj.flyers.all():
                all_sources.add(flyer)

            # Sources from collection property values (if available in context)
            cpvs = review_context.get("collection_property_values", [])
            for cpv in cpvs:
                for source in cpv.sources.all():
                    all_sources.add(source)

            # Sources from aggregated collection property values (if available in context)
            agg_cpvs = review_context.get("aggregated_collection_property_values", [])
            for acpv in agg_cpvs:
                for source in acpv.sources.all():
                    all_sources.add(source)

            # Sort sources by abbreviation for consistent display
            review_context["all_sources"] = sorted(
                all_sources, key=lambda s: s.abbreviation
            )
        except Exception:
            pass

        review_context["allowed_materials"] = self._get_review_materials(
            "allowed_materials"
        )
        review_context["forbidden_materials"] = self._get_review_materials(
            "forbidden_materials"
        )
        review_context["frequency_display"] = _frequency_display_context(obj.frequency)
        user = self.request.user

        try:
            review_context["visible_successors"] = filter_queryset_for_user(
                obj.successors.all(), user
            )
        except Exception:
            review_context["visible_successors"] = obj.successors.none()

        predecessors_qs = (
            obj.predecessors.all()
            .select_related("owner")
            .order_by("-lastmodified_at", "-pk")
        )
        try:
            review_context["visible_predecessors"] = filter_queryset_for_user(
                predecessors_qs, user
            )
        except Exception:
            review_context["visible_predecessors"] = obj.predecessors.none()

        # review_logs is set on the parent context before this method is called
        review_logs = context.get("review_logs") or []
        submitted = next(
            (a for a in review_logs if a.action == ReviewAction.ACTION_SUBMITTED),
            None,
        )
        review_context["review_submitted_action"] = submitted

        return review_context


# Register the specialized review view for Collection model
# This allows the generic object_management:review_item_detail URL to automatically
# delegate to this view when reviewing Collection objects
CollectionReviewItemDetailView.register_for_model(Collection)
CollectionPropertyValueReviewItemDetailView.register_for_model(CollectionPropertyValue)


class CollectionUpdateView(M2MInlineFormSetMixin, UserCreatedObjectUpdateView):
    model = Collection
    form_class = CollectionModelForm
    formset_model = WasteFlyer
    formset_class = WasteFlyerFormSet
    formset_form_class = WasteFlyerModelForm
    formset_helper_class = WasteFlyerFormSetHelper
    relation_field_name = "flyers"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_formset_kwargs(self, **kwargs):
        kwargs.update({"owner": self.request.user})
        return super().get_formset_kwargs(**kwargs)

    def get_initial(self):
        initial = super().get_initial()
        waste_category = self.object.effective_waste_category
        initial.update(
            {
                "waste_category": waste_category.id if waste_category else None,
                "allowed_materials": [
                    mat.id for mat in self.object.effective_allowed_materials
                ],
                "forbidden_materials": [
                    mat.id for mat in self.object.effective_forbidden_materials
                ],
            }
        )
        return initial

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self._formset = self.get_formset()

        if form.is_valid() and self._formset.is_valid():
            return self.form_valid(form)
        else:
            context = self.get_context_data(form=form, formset=self._formset)
            return self.render_to_response(context)

    def _call_super_form_valid(self, form):
        response = super()._call_super_form_valid(form)
        # The flyer formset writes inside the same locked update boundary:
        # the freshly locked object is the M2M target so the content
        # snapshot captures flyer changes for revision and audit.
        self._formset.parent_object = self.object
        self._formset.save()
        return response


class CollectionModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Collection
    include_scope_in_redirect = True


class CollectionReviewFilterView(CollectionListMixin, ReviewObjectFilterView):
    model = Collection
    filterset_class = CollectionListFilterSet
    explorer_url = reverse_lazy("wastecollection-explorer")

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "review"
        kwargs["data"] = data
        return kwargs


# ----------- Collection Utils -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CollectionAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Collection


class CollectionListFileExportView(GenericUserCreatedObjectExportView):
    model_label = "waste_collection.Collection"
    include_row_count_estimate = True


class CollectionAddPropertyValueView(
    UserPassesTestMixin, CollectionPropertyValueCreateView
):
    def test_func(self):
        try:
            self.parent_collection = Collection.objects.get(pk=self.kwargs.get("pk"))
        except Collection.DoesNotExist:
            return False
        self.anchor_collection = (
            self.parent_collection.version_anchor or self.parent_collection
        )
        # Central decision for attaching a CPV to a collection — the same
        # attached-create decision the boundary re-decides under row locks.
        return decide(
            self.request.user,
            "create",
            CollectionPropertyValue,
            parent=self.parent_collection,
        ).allowed

    def get_initial(self):
        initial = super().get_initial()
        anchor = getattr(self, "anchor_collection", None)
        initial["collection"] = anchor.pk if anchor else self.kwargs["pk"]
        return initial

    def get_success_url(self):
        return reverse("collection-detail", kwargs={"pk": self.kwargs["pk"]})

    def forms_valid(self, form, formset):
        """
        Enforce that the new property value is attached to the anchor Collection
        referenced in the URL, regardless of any submitted form value.
        """
        anchor = getattr(self, "anchor_collection", None)
        if not anchor:
            try:
                parent = Collection.objects.get(pk=self.kwargs.get("pk"))
                anchor = parent.version_anchor or parent
            except Collection.DoesNotExist as err:
                raise PermissionDenied("Invalid parent collection.") from err
        # Resolve the create parent before the boundary runs so
        # ``authorize_create`` and ``validate_created_parent`` see the anchor.
        form.instance.collection = anchor
        return self.form_valid(form)


class CollectionCatchmentAddAggregatedPropertyView(
    AggregatedCollectionPropertyValueCreateView
):
    policy_enforced = True

    def get_initial(self):
        initial = super().get_initial()
        user = getattr(self.request, "user", AnonymousUser())
        catchment = get_object_or_404(
            filter_queryset_for_user(CollectionCatchment.objects.all(), user),
            pk=self.kwargs.get("pk"),
        )
        initial["collections"] = filter_queryset_for_user(
            catchment.downstream_collections, user
        )
        return initial


class SelectNewlyCreatedObjectModelSelectOptionsView(OwnedObjectModelSelectOptionsView):
    def get_selected_object(self):
        user = self.request.user
        if not getattr(user, "is_authenticated", False):
            return None
        qs = self.model.objects.filter(owner=user)
        created_at = qs.aggregate(max_created_at=Max("created_at"))["max_created_at"]
        if created_at is None:
            return None
        return qs.filter(created_at=created_at).first()


class CollectorOptions(SelectNewlyCreatedObjectModelSelectOptionsView):
    model = Collector
    permission_required = "waste_collection.view_collector"


class CollectionSystemOptions(SelectNewlyCreatedObjectModelSelectOptionsView):
    model = CollectionSystem
    permission_required = "waste_collection.view_collectionsystem"


class CollectionFrequencyOptions(SelectNewlyCreatedObjectModelSelectOptionsView):
    model = CollectionFrequency
    permission_required = "waste_collection.view_collectionfrequency"


class WasteCategoryOptions(SelectNewlyCreatedObjectModelSelectOptionsView):
    model = WasteCategory
    permission_required = "waste_collection.view_wastecategory"
    template_name = "detail_with_options.html"


class CollectionWasteSamplesView(UserCreatedObjectUpdateView):
    template_name = "collection_samples.html"
    model = Collection
    form_class = CollectionAddWasteSampleForm

    def get_success_url(self):
        return reverse("collection-wastesamples", kwargs={"pk": self.object.pk})

    def get_form(self, form_class=None):
        if self.request.method in ("POST", "PUT"):
            action = self.request.POST.get("submit")
            if action == "Remove":
                return CollectionRemoveWasteSampleForm(**self.get_form_kwargs())
            return CollectionAddWasteSampleForm(**self.get_form_kwargs())
        return super().get_form(self.get_form_class())

    def get_context_data(self, **kwargs):
        kwargs["form_add"] = CollectionAddWasteSampleForm(**self.get_form_kwargs())
        kwargs["form_remove"] = CollectionRemoveWasteSampleForm(
            **self.get_form_kwargs()
        )
        return super().get_context_data(**kwargs)

    def form_valid(self, form):
        action = self.request.POST.get("submit")
        sample = form.cleaned_data["sample"]

        # The M2M change is a content edit on the Collection root: lock it,
        # re-decide edit access, re-validate the submitted reference, and let
        # the snapshot diff record revision and audit for the add/remove.
        with content_mutation(
            self.request.user, self.object, action="edit"
        ) as locked_collection:
            actor = _fresh_actor(self.request.user)
            validate_references(actor, form.cleaned_data)
            self.object = locked_collection

            if action == "Add":
                if locked_collection.samples.filter(pk=sample.pk).exists():
                    messages.info(
                        self.request, "Sample is already linked to this collection."
                    )
                else:
                    locked_collection.samples.add(sample)
                    messages.success(self.request, "Sample linked to collection.")

            elif action == "Remove":
                if locked_collection.samples.filter(pk=sample.pk).exists():
                    locked_collection.samples.remove(sample)
                    messages.success(self.request, "Sample removed from collection.")
                else:
                    messages.info(
                        self.request, "Sample is not linked to this collection."
                    )

        return HttpResponseRedirect(self.get_success_url())


class CollectionPredecessorsView(UserCreatedObjectUpdateView):
    template_name = "collection_predecessors.html"
    model = Collection
    form_class = CollectionAddPredecessorForm

    def get_success_url(self):
        return reverse("collection-predecessors", kwargs={"pk": self.object.pk})

    def get_form(self, form_class=None):
        if self.request.method in ("POST", "PUT"):
            if self.request.POST["submit"] == "Add":
                return CollectionAddPredecessorForm(**self.get_form_kwargs())
            if self.request.POST["submit"] == "Remove":
                return CollectionRemovePredecessorForm(**self.get_form_kwargs())
        else:
            return super().get_form(self.get_form_class())

    def get_context_data(self, **kwargs):
        kwargs["form_add"] = CollectionAddPredecessorForm(**self.get_form_kwargs())
        kwargs["form_remove"] = CollectionRemovePredecessorForm(
            **self.get_form_kwargs()
        )
        return super().get_context_data(**kwargs)

    def form_valid(self, form):
        # Same governed contract as the samples view: the predecessor edge is
        # a content edit on this Collection, so the M2M write runs under the
        # locked root with the submitted reference re-validated. Collection
        # declares no parent_path, so no reassign-level decision exists for
        # the edge — edit on this root plus read on the linked row govern.
        with content_mutation(
            self.request.user, self.object, action="edit"
        ) as locked_collection:
            actor = _fresh_actor(self.request.user)
            validate_references(actor, form.cleaned_data)
            self.object = locked_collection

            if self.request.POST["submit"] == "Add":
                locked_collection.predecessors.add(form.cleaned_data["predecessor"])
            if self.request.POST["submit"] == "Remove":
                locked_collection.predecessors.remove(form.cleaned_data["predecessor"])
        return HttpResponseRedirect(self.get_success_url())


class CollectionModalArchiveView(UserCreatedObjectModalArchiveView):
    model = Collection


# ----------- Maps -----------------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SoilcomDatasetVersionMixin:
    """
    Provides a stable dataset version (dv) string for caching purposes.

    The dv changes only when data visible for the current map scope changes.
    It delegates to ``compute_collection_dataset_version`` so the page-level
    signature tracks the same centrally scoped queryset
    (``scope_queryset``) that the features layer and cache warm-up task use.

    The dv is then exposed to templates via context as "dataset_version".
    """

    dv_scope = None  # 'published' | 'private' | 'review' (optional override per view)

    def get_dv_scope(self):
        # Prefer explicit per-view scope, then URL param, finally default to 'published'
        return (
            getattr(self, "dv_scope", None)
            or self.request.GET.get("scope")
            or "published"
        )

    def get_dataset_version(self) -> str:
        user = getattr(self.request, "user", None)
        return compute_collection_dataset_version(self.get_dv_scope(), user)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["dataset_version"] = self.get_dataset_version()
        return ctx


class WasteCollectionPublishedMapView(
    SoilcomDatasetVersionMixin, GeoDataSetPublishedFilteredMapView
):
    model_name = "WasteCollection"
    template_name = "waste_collection_map.html"
    filterset_class = CollectionFilterSet
    features_layer_api_basename = "api-waste-collection"
    map_title = "Household Waste Collections"
    explorer_url = reverse_lazy("wastecollection-explorer")
    dv_scope = "published"

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "published"
        kwargs["data"] = data
        return kwargs


class WasteCollectionPrivateMapView(
    SoilcomDatasetVersionMixin, GeoDataSetPrivateFilteredMapView
):
    model_name = "WasteCollection"
    template_name = "waste_collection_map.html"
    filterset_class = CollectionFilterSet
    features_layer_api_basename = "api-waste-collection"
    map_title = "My Household Waste Collections"
    explorer_url = reverse_lazy("wastecollection-explorer")
    dv_scope = "private"

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "private"
        kwargs["data"] = data
        return kwargs


class WasteCollectionReviewMapView(
    SoilcomDatasetVersionMixin, GeoDataSetReviewFilteredMapView
):
    model = Collection
    model_name = "WasteCollection"
    template_name = "waste_collection_map.html"
    filterset_class = CollectionFilterSet
    features_layer_api_basename = "api-waste-collection"
    map_title = "Collections in Review"
    explorer_url = reverse_lazy("wastecollection-explorer")
    dv_scope = "review"

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "review"
        kwargs["data"] = data
        return kwargs


@method_decorator(xframe_options_exempt, name="dispatch")
class WasteCollectionPublishedMapIframeView(
    SoilcomDatasetVersionMixin, GeoDataSetPublishedFilteredMapView
):
    model_name = "WasteCollection"
    template_name = "waste_collection_map_iframe.html"
    filterset_class = CollectionFilterSet
    features_layer_api_basename = "api-waste-collection"
    map_title = "Household Waste Collection Europe"
    dv_scope = "published"

    def post_process_map_config(self, map_config):
        map_config = super().post_process_map_config(map_config)
        map_config["applyFilterToFeatures"] = True
        return map_config

    def get_filterset_kwargs(self, filterset_class=None):
        kwargs = super().get_filterset_kwargs(filterset_class)
        data = kwargs.get("data").copy() if kwargs.get("data") else {}
        data["scope"] = "published"
        kwargs["data"] = data
        return kwargs


# Collection-specific review action views with cascade support
# These views extend the base review action views to add property value cascading


class CollectionSubmitForReviewView(
    CollectionReviewActionCascadeMixin, SubmitForReviewView
):
    """Submit a Collection for review and cascade to related property values."""

    pass


class CollectionWithdrawFromReviewView(
    CollectionReviewActionCascadeMixin, WithdrawFromReviewView
):
    """Withdraw a Collection from review and cascade to related property values."""

    pass


class CollectionApproveItemView(CollectionReviewActionCascadeMixin, ApproveItemView):
    """Approve a Collection and cascade to related property values."""

    pass


class CollectionRejectItemView(CollectionReviewActionCascadeMixin, RejectItemView):
    """Reject a Collection and cascade to related property values."""

    pass


# Modal versions
class CollectionSubmitForReviewModalView(
    CollectionReviewActionCascadeMixin, SubmitForReviewModalView
):
    """Modal: Submit a Collection for review with cascade."""

    pass


class CollectionWithdrawFromReviewModalView(
    CollectionReviewActionCascadeMixin, WithdrawFromReviewModalView
):
    """Modal: Withdraw a Collection from review with cascade."""

    pass


class CollectionApproveItemModalView(
    CollectionReviewActionCascadeMixin, ApproveItemModalView
):
    """Modal: Approve a Collection with cascade."""

    pass


class CollectionRejectItemModalView(
    CollectionReviewActionCascadeMixin, RejectItemModalView
):
    """Modal: Reject a Collection with cascade."""

    pass
