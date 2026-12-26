"""Common filters across published roadside-tree snapshots and legacy Hamburg."""

from collections import defaultdict

from django import forms
from django.db.models import Q

from maps.models import GeoDatasetColumnPolicy
from maps.runtime_adapters import MAX_LOCAL_RELATION_FILTER_SEARCH_LENGTH

SEARCH_COLUMNS = {
    "tree": ("scientific_name", "german_name", "genus"),
    "place": ("street", "district", "municipality", "area"),
}
RANGES = {
    "planting_year": ("Planting year", "planting_year"),
    "height": ("Height (m)", "height_m"),
    "stem_circumference": ("Stem circumference (cm)", "stem_circumference_cm"),
    "crown_diameter": ("Crown diameter (m)", "crown_diameter_m"),
}
HAMBURG_COLUMNS = {
    "tree": ("art_latein", "art_deutsch", "gattung_latein", "gattung_deutsch"),
    "place": ("strasse", "stadtteil", "bezirk"),
    "planting_year": ("pflanzjahr",),
    "stem_circumference": ("stammumfang",),
    "crown_diameter": ("kronendurchmesser",),
}


def imported_filter_columns(datasets):
    """Intersect the frozen schema with live public policies in one query."""
    searchable = defaultdict(set)
    numeric = defaultdict(set)
    policies = GeoDatasetColumnPolicy.objects.filter(
        Q(is_searchable=True) | Q(is_filterable=True),
        dataset_id__in=datasets,
        is_visible=True,
    ).values_list("dataset_id", "column_name", "is_filterable")
    for pk, column, filterable in policies:
        schema = datasets[pk].inventory_schema or {}
        spec = schema.get(column, {})
        if spec.get("private"):
            continue
        if spec.get("type") == "text":
            searchable[pk].add(column)
        elif filterable and spec.get("type") in ("integer", "float"):
            numeric[pk].add(column)
    for pk, dataset in datasets.items():
        columns = {}
        for name, candidates in SEARCH_COLUMNS.items():
            fields = tuple(col for col in candidates if col in searchable[pk])
            if fields:
                columns[name] = fields
        for name, (_, col) in RANGES.items():
            if col in numeric[pk]:
                columns[name] = (col,)
        dataset.filter_columns = columns


class RoadsideTreeMapFilters(forms.Form):
    """Validate the same fields for the overview, viewport and detail requests."""

    def __init__(self, inventories, data=None):
        super().__init__(data)
        choices = [(str(d.pk), d.inventory_label) for d in inventories.values()]
        self.fields["inventory"] = forms.ChoiceField(
            required=False,
            choices=[("", "All published inventories"), *choices],
            widget=forms.Select(attrs={"class": "form-select"}),
        )
        self.inventory_filters = {
            str(d.pk): list(d.filter_columns) for d in inventories.values()
        }
        self.available = {
            key for keys in self.inventory_filters.values() for key in keys
        }
        for name, label, hint in (
            ("tree", "Tree name", "e.g. Linde or Tilia"),
            ("place", "Location", "City, district or street"),
        ):
            if name in self.available:
                self.fields[name] = forms.CharField(
                    label=label,
                    required=False,
                    max_length=MAX_LOCAL_RELATION_FILTER_SEARCH_LENGTH,
                    widget=forms.TextInput(
                        attrs={
                            "type": "search",
                            "class": "form-control",
                            "placeholder": hint,
                        }
                    ),
                )
        self.ranges = {}
        for name, (label, _) in RANGES.items():
            if name not in self.available:
                continue
            for suffix, hint in (("min", "Min"), ("max", "Max")):
                attrs = {
                    "class": "form-control",
                    "placeholder": hint,
                    "aria-label": f"{label} {hint.lower()}",
                }
                if name == "planting_year":
                    field = forms.IntegerField(
                        required=False, min_value=1, max_value=9999
                    )
                else:
                    field = forms.FloatField(required=False, min_value=0)
                field.widget.attrs.update(attrs)
                self.fields[f"{name}_{suffix}"] = field
            self.ranges[name] = (label, self[f"{name}_min"], self[f"{name}_max"])

    @property
    def measurements(self):
        return [
            fields for name, fields in self.ranges.items() if name != "planting_year"
        ]

    def clean(self):
        data = super().clean()
        allowed = self.inventory_filters.get(data.get("inventory"), self.available)
        for name in (SEARCH_COLUMNS.keys() | RANGES.keys()) - set(allowed):
            keys = [name] if name in SEARCH_COLUMNS else [f"{name}_min", f"{name}_max"]
            if any(self.data.get(key) for key in keys):
                raise forms.ValidationError("This filter is unavailable.")
        for name, (label, *_) in self.ranges.items():
            low, high = data.get(f"{name}_min"), data.get(f"{name}_max")
            if low is not None and high is not None and low > high:
                self.add_error(f"{name}_max", f"{label} maximum is below the minimum.")
        return data

    @property
    def active(self):
        return {
            key: value
            for key, value in self.cleaned_data.items()
            if value not in ("", None)
        }

    def select(self, inventories):
        filters = self.active
        selected = filters.pop("inventory", None)
        required = {key.removesuffix("_min").removesuffix("_max") for key in filters}
        return {
            relation: dataset
            for relation, dataset in inventories.items()
            if (not selected or selected == str(dataset.pk))
            and required <= dataset.filter_columns.keys()
        }, filters


def filter_predicate(dataset, filters):
    # Identifiers come only from the fixed column lists above. Search literally
    # across one row, separating fields so substrings cannot span columns.
    clauses, params = [], []
    for key, value in filters.items():
        if key in SEARCH_COLUMNS:
            fields = ", ".join(dataset.filter_columns[key])
            if key == "place" and dataset.filter_columns is HAMBURG_COLUMNS:
                fields += ", 'Hamburg'"
            clauses.append(f"strpos(lower(concat_ws(E'\\n', {fields})), lower(%s)) > 0")
        else:
            name, suffix = key.rsplit("_", 1)
            (column,) = dataset.filter_columns[name]
            operator = ">=" if suffix == "min" else "<="
            clauses.append(f"{column} {operator} %s")
        params.append(value)
    return " AND ".join(clauses), params
