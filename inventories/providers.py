"""Installed inventory algorithms and optional links from scenarios to projects."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import import_module

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models

from utils.apps import app_contributions


@dataclass(frozen=True)
class ScenarioLink:
    name: str
    model: str
    label: str
    autocomplete_url: str
    help_text: str


def install_scenario_links(scenario):
    """Add nullable relations during model loading. Each product owns its migration."""
    links = {}
    for link in app_contributions("scenario_links"):
        if hasattr(scenario, link.name):
            raise ImproperlyConfigured(f"Duplicate scenario field: {link.name}")
        scenario.add_to_class(
            link.name,
            models.ForeignKey(
                link.model,
                on_delete=models.SET_NULL,
                null=True,
                blank=True,
                related_name="scenarios",
                help_text=link.help_text,
            ),
        )
        links[link.name] = link
    return links


@dataclass(frozen=True)
class InventoryProvider:
    module: str
    alias: str | None = None
    legacy_paths: tuple[str, ...] = ()
    moved_functions: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def references(self, function_name=None):
        names = [self.module]
        if self.alias:
            names.append(self.alias)
        names.extend(self.legacy_paths)
        names.extend(self.moved_functions.get(function_name, ()))
        return names


def installed_providers():
    return [
        config.inventory_provider
        for config in apps.get_app_configs()
        if hasattr(config, "inventory_provider")
    ]


def find_provider(module, function_name=None):
    providers = installed_providers()
    # A single function may have moved out of a still-installed module.
    for provider in providers:
        if module in provider.moved_functions.get(function_name, ()):
            return provider
    return next((p for p in providers if module in p.references()), None)


def import_provider(module, function_name=None):
    provider = find_provider(module, function_name)
    if provider is None:
        raise ModuleNotFoundError(f"No installed inventory provider for {module!r}")
    return import_module(provider.module)
