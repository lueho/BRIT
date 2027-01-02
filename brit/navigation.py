"""Shared link and discovery card contracts for installed applications."""

from dataclasses import dataclass

from django.apps import apps

from utils.apps import app_contributions


@dataclass(frozen=True)
class SiteLink:
    label: str
    url_name: str
    icon: str
    order: int
    app_labels: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ModuleLink(SiteLink):
    image_path: str
    image_alt: str
    description: str
    permission: str | None = None
    card_order: int | None = None
    card_icon: str | None = None
    image_container: str = "card-img-top"
    image_padding: bool = False


def get_module_links(user):
    # Error pages and templates rendered without a request may have no user.
    has_perm = getattr(user, "has_perm", None)
    links = []
    for config in apps.get_app_configs():
        link = getattr(config, "module_link", None)
        if link and (not link.permission or (has_perm and has_perm(link.permission))):
            links.append(link)
    return sorted(links, key=lambda link: link.order)


def get_site_links():
    return sorted(app_contributions("site_links"), key=lambda link: link.order)
