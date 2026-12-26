from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import TemplateView

from utils.object_management.policy import visible_queryset
from utils.object_management.views import (
    OwnedObjectModelSelectOptionsView,
    PrivateObjectListView,
    PublishedObjectListView,
    UserCreatedObjectAutocompleteView,
    UserCreatedObjectCreateView,
    UserCreatedObjectDetailView,
    UserCreatedObjectModalDeleteView,
    UserCreatedObjectUpdateView,
)

from .forms import PropertyModelForm, UnitModelForm
from .models import Property, Unit


class PropertiesExplorerView(TemplateView):
    template_name = "properties_explorer.html"


# ----------- Unit CRUD ------------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------
class UnitPublishedListView(PublishedObjectListView):
    model = Unit
    explorer_url = reverse_lazy("properties-explorer")


class UnitPrivateListView(PrivateObjectListView):
    model = Unit
    explorer_url = reverse_lazy("properties-explorer")


class UnitCreateView(UserCreatedObjectCreateView):
    model = Unit
    form_class = UnitModelForm
    permission_required = ("properties.add_unit",)


class UnitDetailView(UserCreatedObjectDetailView):
    model = Unit


class UnitUpdateView(UserCreatedObjectUpdateView):
    model = Unit
    form_class = UnitModelForm


class UnitModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Unit


class UnitAutocompleteView(UserCreatedObjectAutocompleteView):
    """Autocomplete view for Unit selection."""

    model = Unit
    search_lookups = ["name__icontains", "symbol__icontains"]
    value_fields = ["name", "symbol"]
    filter_lookups = ("property__id",)


class WeightFractionUnitAutocompleteView(UnitAutocompleteView):
    """Autocomplete restricted to mass-fraction units (%, g/kg, ...)."""

    def hook_queryset(self, queryset):
        return super().hook_queryset(queryset).filter(Unit.weight_fraction_q())


# ----------- Property CRUD --------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class PropertyPublishedListView(PublishedObjectListView):
    model = Property
    explorer_url = reverse_lazy("properties-explorer")


class PropertyPrivateListView(PrivateObjectListView):
    model = Property
    explorer_url = reverse_lazy("properties-explorer")


class PropertyAutocompleteView(UserCreatedObjectAutocompleteView):
    """Autocomplete view for generic Property selection."""

    model = Property
    search_lookups = ["name__icontains"]
    value_fields = ["name"]


class PropertyCreateView(UserCreatedObjectCreateView):
    model = Property
    form_class = PropertyModelForm
    permission_required = ("properties.add_property",)


class PropertyDetailView(UserCreatedObjectDetailView):
    model = Property


class PropertyUpdateView(UserCreatedObjectUpdateView):
    model = Property
    form_class = PropertyModelForm


class PropertyModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Property


class PropertyUnitOptionsView(OwnedObjectModelSelectOptionsView):
    model = Property
    include_empty_option = False
    permission_required = set()

    def get_selected_object(self):
        return self.object_list.first()

    def get_queryset(self):
        user = self.request.user
        obj = get_object_or_404(
            visible_queryset(user, Property.objects.all()), pk=self.kwargs.get("pk")
        )
        return visible_queryset(user, obj.allowed_units.all())
