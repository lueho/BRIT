# Architecture Overview

This document provides a durable, high-level view of BRIT architecture. It is intended to explain system shape and boundaries, not to serve as a workflow runbook.

## System Context

- **Application type**
  BRIT is a modular Django application.

- **Primary services**
  PostgreSQL with PostGIS stores relational and geospatial data. Redis and Celery support asynchronous tasks.

- **Execution model**
  BRIT is developed and operated in a containerized environment.

## Major Building Blocks

- **Django apps**
  Domain functionality is split across apps. See [Applications Overview](applications.md).

- **Shared utilities**
  Cross-cutting patterns live in `utils/`.

- **Frontend layer**
  The UI is based on Bootstrap, Django templates, and JavaScript. New frontend work should avoid jQuery.

- **Background processing**
  Long-running or asynchronous work is delegated to Celery tasks.

- **APIs**
  BRIT exposes resource-oriented endpoints for internal and external integrations.

## Architectural Patterns

- **Modular domains**
  Keep domain logic inside app boundaries.

- **Layered imports**
  Lower-level apps define generic contracts; higher-level/domain apps fill them in
  through concrete models, serializers, or app-startup registration. Shared utilities
  must not import source-domain or reference-data apps for optional domain features.

- **Installed apps**
  The [installation settings](../../README.md#choosing-the-installed-modules)
  select the foundation or an installation with selected sources and products. Each app declares
  its own `object_policies` using local, lowercase model names. The object
  management registry adds the app label at startup. Apps can also contribute
  `role_crud_models`, `privileged_role_permissions` and review hooks.
  Declare root URL mounts in `brit_url_mounts` and navigation in `module_link`
  or `site_links` on the app config. Source plugins use the shared Sources
  registry for domain routes. A nested product such as Waste Atlas owns
  its own routes, including redirects, so its parent can run independently.

- **Inventory integrations**
  Apps declare algorithms through `inventory_provider`, including aliases for
  saved jobs. A product can declare a `ScenarioLink` in `scenario_links` on
  its app config. Inventories adds these nullable relationships during model
  loading and uses them in forms, admin and permission-filtered scenario pages.
  The product owns the migration. For example, `closecycle.0009_scenario_showcase`
  replaces `inventories.0010_scenario_showcase` so existing installations keep
  the same column and assignments. An installation that adds CLOSECYCLE later
  gets the column when it runs migrations.

- **App-owned sitemap contributions**
  The sitemap is composed in `brit.sitemap_registry`. Each app registers the public,
  indexable routes it owns from `AppConfig.ready()`; the curated tuple lives in the
  app's own `sitemap.py` next to its URLconf. Source-domain plugins declare
  `sitemap_items` on their `SourceDomainPlugin` instead and are forwarded by
  `sources.registry`. Create/modal forms, autocompletes, user-scoped lists, and API
  endpoints do not belong in the sitemap; a test asserts every entry still resolves
  and serves a public HTML page to anonymous requests.

- **Bibliography-backed attribution**
  Models that expose `sources` relations own those `bibliography.Source` fields in their
  concrete app. `utils.properties` provides numeric measurement helpers only and does
  not define or serialize bibliography attribution.

- **Reusable base abstractions**
  Shared object lifecycle, ownership, permissions, and export behavior are implemented centrally and reused across apps.

- **Class-based views**
  Views favor composition and inheritance for consistency.

- **Signals and initial data hooks**
  Signals and `ensure_initial_data()` patterns are used where cross-cutting setup must stay centralized. See [Initial Data Management](initial_data_management.md).

## Documentation Boundaries

- **Development commands**
  See [Guidelines](guidelines.md).

- **Deployment and runtime operations**
  See [Deployment Overview](architecture/deployment.md) and [Operations](../03_operations/operations.md).

- **Detailed data flow**
  See [architecture/data_flow.md](architecture/data_flow.md).

_Last updated: 2026-06-16_
