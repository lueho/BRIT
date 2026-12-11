from django_filters import CharFilter, ModelChoiceFilter
from django_tomselect.forms import TomSelectConfig
from django_tomselect.widgets import TomSelectModelWidget

from maps.models import Catchment
from utils.filters import UserCreatedObjectScopedFilterSet

from .models import (
    FactorLookupTable,
    InventoryFactor,
    Scenario,
    StreamTemplate,
    TemporalProfile,
)


class ScenarioFilterSet(UserCreatedObjectScopedFilterSet):
    name = ModelChoiceFilter(
        queryset=Scenario.objects.all(),
        field_name="name",
        label="Name",
        widget=TomSelectModelWidget(
            config=TomSelectConfig(
                url="scenario-autocomplete",
                label_field="name",
            ),
        ),
    )
    catchment = ModelChoiceFilter(
        queryset=Catchment.objects.all(),
        widget=TomSelectModelWidget(
            config=TomSelectConfig(
                url="catchment-autocomplete",
                label_field="name",
            ),
        ),
    )

    class Meta:
        model = Scenario
        fields = ["scope", "name", "catchment"]


class InventoryFactorFilterSet(UserCreatedObjectScopedFilterSet):
    name = CharFilter(lookup_expr="icontains", label="Name")
    symbol = CharFilter(lookup_expr="icontains", label="Symbol")

    class Meta:
        model = InventoryFactor
        fields = ["scope", "name", "symbol", "material"]


class FactorLookupTableFilterSet(UserCreatedObjectScopedFilterSet):
    name = CharFilter(lookup_expr="icontains", label="Name")

    class Meta:
        model = FactorLookupTable
        fields = ["scope", "name", "material"]


class TemporalProfileFilterSet(UserCreatedObjectScopedFilterSet):
    name = CharFilter(lookup_expr="icontains", label="Name")

    class Meta:
        model = TemporalProfile
        fields = ["scope", "name", "material"]


class StreamTemplateFilterSet(UserCreatedObjectScopedFilterSet):
    name = CharFilter(lookup_expr="icontains", label="Name")

    class Meta:
        model = StreamTemplate
        fields = ["scope", "name", "material"]
