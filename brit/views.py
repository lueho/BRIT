import time

from django.core.cache import cache
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.generic import TemplateView

from brit.featured import get_featured_destinations
from brit.navigation import get_module_links
from utils.apps import app_contributions
from utils.views import BreadcrumbContextMixin


@method_decorator(xframe_options_exempt, name="dispatch")
class HomeView(TemplateView):
    template_name = "home.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["featured_destinations"] = get_featured_destinations()
        context["module_cards"] = sorted(
            get_module_links(self.request.user),
            key=lambda link: link.card_order or link.order,
        )
        return context


class AboutView(BreadcrumbContextMixin, TemplateView):
    template_name = "about.html"
    breadcrumb_page_title = "About"


class LearningView(BreadcrumbContextMixin, TemplateView):
    template_name = "learning.html"
    breadcrumb_page_title = "Learning"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["biocycle_links"] = app_contributions("biocycle_links")
        return context


class PrivacyPolicyView(BreadcrumbContextMixin, TemplateView):
    template_name = "privacy_policy.html"
    breadcrumb_page_title = "Privacy Policy"


class CacheTestView(View):
    def get(self, request):
        cache_key = "cache_test"
        cache_time = 30  # Cache for 30 seconds

        # Try to get the value from the cache
        cached_value = cache.get(cache_key)

        if cached_value is None:
            # If not in cache, perform a "heavy" operation
            time.sleep(2)  # Simulate a time-consuming operation
            cached_value = f"This value was calculated at {time.time()}"

            # Store the result in the cache
            cache.set(cache_key, cached_value, cache_time)

            return HttpResponse(f"Calculated value: {cached_value}")
        else:
            return HttpResponse(f"Cached value: {cached_value}")


def health_check(request):
    """Returns a 200 OK response."""
    return HttpResponse(status=200)
