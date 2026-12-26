import os
import sys
from pathlib import Path

from .settings import *

SITE_ID = 1

DEBUG = True

ALLOWED_HOSTS = ["localhost", "127.0.0.1", "host.docker.internal", "testserver"]

MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", BASE_DIR / "media"))
MEDIA_URL = "/media/"
FILE_EXPORT_USE_LOCAL_STORAGE = True

STORAGES["default"] = {
    "BACKEND": "django.core.files.storage.FileSystemStorage",
    "OPTIONS": {"location": str(MEDIA_ROOT)},
}

if not os.environ.get("EMAIL_HOST"):
    MAILERS = {
        **MAILERS,
        "default": {
            "BACKEND": "django.core.mail.backends.console.EmailBackend",
        },
    }

# Only install debug toolbar if not running tests
TESTING = "test" in sys.argv

if not TESTING:
    INSTALLED_APPS.append("debug_toolbar")
    DEBUG_TOOLBAR_CONFIG = {
        "SHOW_TOOLBAR_CALLBACK": lambda request: "/api/" not in request.path,
    }
    MIDDLEWARE.insert(0, "debug_toolbar.middleware.DebugToolbarMiddleware")

INTERNAL_IPS = ALLOWED_HOSTS

DATABASES["default"] = {
    "ENGINE": "django.contrib.gis.db.backends.postgis",
    "NAME": os.environ.get("POSTGRES_DB"),
    "USER": os.environ.get("POSTGRES_USER"),
    "PASSWORD": os.environ.get("POSTGRES_PASSWORD"),
    "HOST": os.environ.get("POSTGRES_HOST"),
    "PORT": os.environ.get("POSTGRES_PORT"),
}

CRISPY_FAIL_SILENTLY = False

# Development logging: emit our app logs to console
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        # Django core
        "django": {"handlers": ["console"], "level": "INFO"},
        # Our packages
        "utils.object_management": {
            "handlers": ["console"],
            "level": "DEBUG",
            "propagate": False,
        },
    },
}
