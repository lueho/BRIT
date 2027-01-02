from django.forms.widgets import Media, SelectMultiple
from django_tomselect.widgets import TomSelectModelMultipleWidget


class SourceListWidget(SelectMultiple):
    """
    Widget that displays selected sources as a list (one per line) and uses
    TomSelect autocomplete for adding new sources.

    This avoids loading thousands of sources into the page while still showing
    selected sources with full titles for easy distinction.

    Usage:
        sources = ModelMultipleChoiceField(
            queryset=Source.objects.none(),  # Don't pre-load all sources
            widget=SourceListWidget(
                autocomplete_url='source-autocomplete',
                label_field='label'
            ),
            required=False
        )
    """

    template_name = "widgets/source_list_widget.html"

    def __init__(
        self,
        attrs=None,
        autocomplete_url=None,
        label_field="label",
        can_create_source=False,
        can_create_author=False,
    ):
        self.autocomplete_url = autocomplete_url or "source-autocomplete"
        self.label_field = label_field
        self.can_create_source = can_create_source
        self.can_create_author = can_create_author
        super().__init__(attrs)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["autocomplete_url"] = self.autocomplete_url
        context["widget"]["label_field"] = self.label_field
        context["widget"]["can_create_source"] = self.can_create_source
        context["widget"]["can_create_author"] = (
            self.can_create_source and self.can_create_author
        )
        return context

    @property
    def media(self):
        """
        Include the TomSelect library alongside this widget's own assets.

        ``source_list_widget.js`` calls ``new TomSelect(...)``, which is only
        defined by ``django-tomselect.js``. Without it the whole widget
        initialisation fails on forms that have no other django_tomselect
        field (e.g. AnalyticalMethodModelForm). Reusing the package widget's
        media keeps paths consistent with its minification/framework config,
        and forms.Media merging dedupes it on forms that already load it.
        """
        own = Media(
            css={"all": ("utils/css/source_list_widget.min.css",)},
            js=("utils/js/source_list_widget.js",),
        )
        return TomSelectModelMultipleWidget().media + own
