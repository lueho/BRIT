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
    operating_parameter_symbols = {
        "temperature": ("°C", "degC", "K", "°F", "degF"),
        "pressure": ("bar", "mbar", "Pa", "kPa", "MPa", "atm", "psi"),
        "residence_time": ("s", "min", "h", "d", "yr", "a"),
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
        "energy_demand": ("kWh/kg", "kWh/t", "MJ/kg", "GJ/t", "kJ/kg"),
        "yield": (
            "%",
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
    operating_parameter_names = {
        "temperature": ("celsius", "kelvin", "fahrenheit"),
        "pressure": ("pascal",),
        "residence_time": ("second", "minute", "hour", "day", "year"),
        "yield": ("percent",),
    }
    absolute_energy_symbols = ("kWh", "MJ", "GJ", "MWh")

    @staticmethod
    def match_unit_symbols(symbols):
        return Q(symbol__in=symbols) | Q(name__in=symbols)

    def filter_by_lookup(self, queryset, lookup, value):
        if lookup != "parameter__operating_parameter":
            return super().filter_by_lookup(queryset, lookup, value)

        if value == "ph":
            relevant = Q(dimensionless=True)
        elif symbols := self.operating_parameter_symbols.get(value):
            relevant = self.match_unit_symbols(symbols)
            for name in self.operating_parameter_names.get(value, ()):
                relevant |= Q(name__iexact=name) | Q(symbol__iexact=name)
        else:
            return queryset

        priorities = [When(relevant, then=0)]
        if value == "energy_demand":
            priorities.append(
                When(self.match_unit_symbols(self.absolute_energy_symbols), then=1)
            )
        return queryset.alias(
            parameter_priority=Case(*priorities, default=len(priorities))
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
