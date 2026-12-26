from django.db.models import Case, Q, When
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import TemplateView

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
    filter_lookups = ("property__id", "parameter__operating_parameter")
    operating_parameter_units = {
        "temperature": (
            "°C",
            "degC",
            "celsius",
            "K",
            "kelvin",
            "°F",
            "degF",
            "fahrenheit",
        ),
        "pressure": ("bar", "mbar", "Pa", "kPa", "MPa", "atm", "psi", "pascal"),
        "residence_time": (
            "s",
            "min",
            "h",
            "d",
            "yr",
            "a",
            "second",
            "minute",
            "hour",
            "day",
            "year",
        ),
        "throughput": (
            "kg/h",
            "t/a",
            "t/h",
            "t/d",
            "kg/d",
            "kg/s",
            "Mg/a",
            "m3/h",
            "m³/h",
        ),
        "energy_demand": (
            "kWh",
            "MJ",
            "GJ",
            "kWh/kg",
            "kWh/t",
            "MJ/kg",
            "GJ/t",
            "MWh",
            "kJ/kg",
        ),
        "yield": (
            "%",
            "percent",
            "kg/kg",
            "g/kg",
            "t/t",
            "kg/t",
            "m3/t",
            "m³/t",
            "Nm3/t",
            "L/t",
        ),
    }

    def filter_by_lookup(self, queryset, lookup, value):
        if lookup != "parameter__operating_parameter":
            return super().filter_by_lookup(queryset, lookup, value)

        if value == "ph":
            relevant = Q(dimensionless=True)
        elif tokens := self.operating_parameter_units.get(value):
            relevant = Q()
            for token in tokens:
                relevant |= Q(symbol__iexact=token) | Q(name__iexact=token)
        else:
            return queryset
        return queryset.alias(
            parameter_priority=Case(When(relevant, then=0), default=1)
        )

    def order_queryset(self, queryset):
        queryset = super().order_queryset(queryset)
        if "parameter_priority" in queryset.query.annotations:
            return queryset.order_by("parameter_priority", *queryset.query.order_by)
        return queryset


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
        obj = get_object_or_404(self.model, id=self.kwargs.get("pk"))
        return obj.allowed_units.all()
