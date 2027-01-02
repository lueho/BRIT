"""Root-level public and historical routes contributed by source plugins."""

from django.urls import include, path

from sources.registry import (
    get_source_domain_legacy_redirects,
    get_source_domain_public_mounts,
)

urlpatterns = [
    *[
        path(redirect.mount_path, include(redirect.urlconf))
        for redirect in get_source_domain_legacy_redirects()
    ],
    *[
        path(public_mount.mount_path, include(public_mount.urlconf))
        for public_mount in get_source_domain_public_mounts()
    ],
]
