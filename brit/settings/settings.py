import os
import ssl
from pathlib import Path
from urllib.parse import urlparse

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent.parent

SECRET_KEY = os.environ.get("SECRET_KEY", default=get_random_secret_key())

# Security settings
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

# Use custom test runner that loads initial data
TEST_RUNNER = "utils.tests.testrunner.SerialAwareTestRunner"

ALLOWED_HOSTS = []

BRIT_CORE_ONLY = os.environ.get("BRIT_CORE_ONLY", "").lower() in {"1", "true", "yes"}

_SOURCE_DOMAINS = (
    "roadside_trees",
    "urban_green_spaces",
    "greenhouses",
    "waste_collection",
    "sotasen",
)


def _enabled_modules(setting, available):
    if BRIT_CORE_ONLY:
        return ()
    if setting not in os.environ:
        return tuple(available)
    selected = {name.strip() for name in os.environ[setting].split(",") if name.strip()}
    unknown = selected.difference(available)
    if unknown:
        raise ImproperlyConfigured(
            f"Unknown {setting}: {', '.join(sorted(unknown))}. "
            f"Available: {', '.join(available)}"
        )
    return tuple(name for name in available if name in selected)


BRIT_SOURCE_DOMAINS = _enabled_modules("BRIT_SOURCE_DOMAINS", _SOURCE_DOMAINS)
_PRODUCT_APPS = {}
if "waste_collection" in BRIT_SOURCE_DOMAINS:
    _PRODUCT_APPS["waste_atlas"] = "sources.waste_collection.waste_atlas"
_PRODUCT_APPS["closecycle"] = "case_studies.closecycle"
_PRODUCT_APPS["simucf"] = "interfaces.simucf"
BRIT_PRODUCTS = _enabled_modules("BRIT_PRODUCTS", _PRODUCT_APPS)
DOMAIN_APPS = []
if not BRIT_CORE_ONLY:
    DOMAIN_APPS = [
        "django.contrib.gis",
        "rest_framework_gis",
        "leaflet",
        "maps.apps.MapsConfig",
        "distributions.apps.DistributionsConfig",
        "bibliography.apps.BibliographyConfig",
        "materials.apps.MaterialsConfig",
        "maps.population.apps.PopulationConfig",
        "processes",
        "inventories.apps.InventoriesConfig",
        "sources.apps.SourcesConfig",
        *(f"sources.{name}" for name in BRIT_SOURCE_DOMAINS),
        "layer_manager.apps.LayerManagerConfig",
        *(_PRODUCT_APPS[name] for name in BRIT_PRODUCTS),
    ]

INSTALLED_APPS = [
    "django.contrib.sites",
    "registration",
    "turnstile",
    "django_tomselect",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sitemaps",
    "django.contrib.postgres",
    "crispy_forms",
    "crispy_bootstrap5",
    "extra_views",
    "rest_framework",
    "rest_framework.authtoken",
    "cookie_consent",
    "ambient_toolbox",
    "users.apps.UsersConfig",
    "utils.apps.UtilsConfig",
    "brit.apps.BRITConfig",
    *DOMAIN_APPS,
    "utils.file_export.apps.FileExportConfig",
    "utils.properties.apps.PropertiesConfig",
    "utils.object_management.apps.ObjectManagementConfig",
    "django.forms",
    "django_filters",
]

POSTGRES_ENGINE = (
    "django.db.backends.postgresql"
    if BRIT_CORE_ONLY
    else "django.contrib.gis.db.backends.postgis"
)
MAP_MIDDLEWARE = [] if BRIT_CORE_ONLY else ["maps.middleware.CacheMonitoringMiddleware"]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "utils.middleware.DynamicRedirectFallbackMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "ambient_toolbox.middleware.current_user.CurrentUserMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    *MAP_MIDDLEWARE,
    "django_tomselect.middleware.TomSelectMiddleware",
]

ROOT_URLCONF = "brit.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            os.path.join(BASE_DIR, "users", "templates"),
            os.path.join(BASE_DIR, "brit", "templates"),
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "brit.context_processors.google_analytics",
                "django_tomselect.context_processors.tomselect",
            ],
        },
    },
]

WSGI_APPLICATION = "brit.wsgi.application"

# Database settings
DATABASES = {}  # Specified in local.py for development and heroku.py for production
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_L10N = True
USE_TZ = True

# Admin
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME")

# Default object owner
DEFAULT_OBJECT_OWNER_USERNAME = os.environ.get("DEFAULT_OBJECT_OWNER_USERNAME")

# Default category used to classify substrate materials in sample filtering
SAMPLE_SUBSTRATE_CATEGORY_NAME = os.environ.get(
    "SAMPLE_SUBSTRATE_CATEGORY_NAME",
    "Bioresource",
)

# Django registration settings
ACCOUNT_ACTIVATION_DAYS = 2
REGISTRATION_AUTO_LOGIN = True
REGISTRATION_DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL")

# Cloudflare Turnstile (bot protection on registration form)
# Keys are provided via environment variables.
# Dummy keys are used automatically by django-turnstile when not set (development).
if _turnstile_sitekey := os.environ.get("TURNSTILE_SITEKEY"):
    TURNSTILE_SITEKEY = _turnstile_sitekey
if _turnstile_secret := os.environ.get("TURNSTILE_SECRET"):
    TURNSTILE_SECRET = _turnstile_secret

# Use the custom registration form with Turnstile
REGISTRATION_FORM = "users.forms.UserRegistrationForm"

# Login settings
LOGIN_REDIRECT_URL = "home"
LOGIN_URL = "/users/login/"

REDIS_URL = os.environ.get("REDIS_URL")


def _redis_connection_pool_kwargs(redis_url):
    if redis_url and urlparse(redis_url).scheme == "rediss":
        return {"ssl_cert_reqs": None}
    return {}


def _redis_ssl_settings(redis_url, certificate_requirement=ssl.CERT_NONE):
    if redis_url and urlparse(redis_url).scheme == "rediss":
        return {"ssl_cert_reqs": certificate_requirement}
    return None


# Redis and Caching
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "COMPRESSOR": "django_redis.compressors.zlib.ZlibCompressor",
            "IGNORE_EXCEPTIONS": True,
            "CONNECTION_POOL_KWARGS": _redis_connection_pool_kwargs(REDIS_URL),
        },
    },
    "geojson": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "TIMEOUT": 86400,  # 24 hours
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "COMPRESSOR": "django_redis.compressors.zlib.ZlibCompressor",
            "IGNORE_EXCEPTIONS": True,
            "CONNECTION_POOL_KWARGS": _redis_connection_pool_kwargs(REDIS_URL),
            "KEY_PREFIX": "geojson",  # Differentiate keys for the geojson cache
        },
    },
}

# Use the geojson cache for all geojson-related operations
GEOJSON_CACHE = "geojson"

GEOJSON_STATIC_REGION_NAMES = ("Europe (NUTS)",)

# Identifies the deployed release (Heroku dyno metadata sets
# HEROKU_RELEASE_VERSION); used to scope per-release startup work.
RELEASE_ID = os.environ.get("HEROKU_RELEASE_VERSION", "")


SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"

# AWS S3 settings
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY")
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME")
AWS_DEFAULT_REGION = os.environ.get("AWS_DEFAULT_REGION")
AWS_S3_SIGNATURE_VERSION = "s3v4"
AWS_S3_CUSTOM_DOMAIN = f"{AWS_STORAGE_BUCKET_NAME}.s3.amazonaws.com"
AWS_S3_USE_SSL = True
AWS_S3_OBJECT_PARAMETERS = {"CacheControl": "max-age=2592000"}


MEDIAFILES_LOCATION = "media"
MEDIA_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/{MEDIAFILES_LOCATION}/"

STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
        "OPTIONS": {
            "bucket_name": AWS_STORAGE_BUCKET_NAME,
            "custom_domain": AWS_S3_CUSTOM_DOMAIN,
            "location": MEDIAFILES_LOCATION,
        },
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

STATIC_URL = "/static/"

# REST settings
REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_FILTER_BACKENDS": ("django_filters.rest_framework.DjangoFilterBackend",),
    # Throttle rates for rate limiting (applied per-view via throttle_classes)
    "DEFAULT_THROTTLE_RATES": {
        "anon": "10/minute",
        "user": "60/minute",
        "waste_atlas": "300/minute",
        # Per-subnet limit for anonymous GeoJSON requests. Keeps map browsing
        # comfortable for real users while throttling crawlers that hammer the
        # large geometry endpoints from a whole network block.
        "geojson_anon": "60/minute",
    },
}


def _parse_email_port(raw_port):
    try:
        return int(raw_port)
    except ValueError:
        return raw_port


def _smtp_mailer_options():
    host = os.environ.get("EMAIL_HOST") or "localhost"
    raw_port = os.environ.get("EMAIL_PORT")
    if not raw_port:
        if host.startswith("[") and "]:" in host:
            bracketed_host, raw_port = host.rsplit("]:", 1)
            host = bracketed_host[1:]
        elif host.count(":") == 1:
            host, raw_port = host.rsplit(":", 1)

    options = {
        "host": host,
        "username": os.environ.get("EMAIL_HOST_USER"),
        "password": os.environ.get("EMAIL_HOST_PASSWORD"),
        "use_ssl": os.environ.get("EMAIL_USE_SSL", "false").lower()
        in {"1", "true", "yes", "on"},
    }
    if raw_port:
        options["port"] = _parse_email_port(raw_port)
    return options


# Email settings
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": _smtp_mailer_options(),
    },
}
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL")
SERVER_EMAIL = os.environ.get("SERVER_EMAIL", DEFAULT_FROM_EMAIL)

_admin_name = os.environ.get("ADMIN_NAME")
_admin_email = os.environ.get("ADMIN_EMAIL")
ADMINS = [(_admin_name, _admin_email)] if _admin_name and _admin_email else []

# Additional packages settings
GOOGLE_ANALYTICS_KEY = os.environ.get("GOOGLE_ANALYTICS_KEY")

ENABLE_PDF_PARSING = os.environ.get("ENABLE_PDF_PARSING", "false").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

AUTO_ENQUEUE_URL_CHECKS = os.environ.get("AUTO_ENQUEUE_URL_CHECKS", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

CRISPY_ALLOWED_TEMPLATE_PACKS = ("bootstrap5",)
CRISPY_TEMPLATE_PACK = "bootstrap5"

COOKIE_CONSENT_NAME = "cookie_consent"

CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_BROKER_USE_SSL = _redis_ssl_settings(REDIS_URL)
CELERY_REDIS_BACKEND_USE_SSL = _redis_ssl_settings(REDIS_URL)

# Number of days exported files remain available for re-download before they
# are removed from storage.
FILE_EXPORT_RETENTION_DAYS = int(os.environ.get("FILE_EXPORT_RETENTION_DAYS", "7"))

# Calendar-based (crontab) schedules, not timedelta: a timedelta interval
# restarts from whenever beat last ran, and the beat schedule state file is
# ephemeral on Heroku (dynos restart at least daily, wiping it). With
# crontab, the next run is computed from the wall clock, so restarts cannot
# keep deferring the task indefinitely.
CELERY_BEAT_SCHEDULE = {
    "cleanup-expired-user-exports": {
        "task": "utils.file_export.generic_tasks.cleanup_expired_exports",
        "schedule": crontab(hour=4, minute=0),
    },
    # Remove accounts that never activated within ACCOUNT_ACTIVATION_DAYS,
    # e.g. registrations whose activation email bounced.
    "cleanup-expired-registrations": {
        "task": "users.tasks.cleanup_expired_registrations",
        "schedule": crontab(hour=5, minute=0),
    },
}

if not BRIT_CORE_ONLY:
    # Safety net for the GeoJSON caches: data changes already trigger warmup
    # via signals, and a warmup is queued on every worker start, but a daily
    # pass also covers cache evictions/flushes that no signal observes.
    CELERY_BEAT_SCHEDULE["warm-geojson-caches"] = {
        "task": "warm_all_geojson_caches",
        "schedule": crontab(hour=3, minute=0),
        "kwargs": {"queue_subtasks": True},
    }
    # Monthly re-validation catches link rot on municipal pages and covers
    # sources imported before the post-save URL check existed.
    CELERY_BEAT_SCHEDULE["recheck-stale-source-urls"] = {
        "task": "check_stale_source_urls",
        "schedule": crontab(day_of_month=1, hour=2, minute=30),
    }

if "waste_collection" in BRIT_SOURCE_DOMAINS:
    # Orphans also arise from API mutations and imports, which do not trigger
    # the post-save cleanup in the collection form.
    CELERY_BEAT_SCHEDULE["cleanup-orphaned-waste-flyers"] = {
        "task": "cleanup_orphaned_waste_flyers",
        "schedule": crontab(hour=4, minute=30),
    }

GEO_BORDER_TOLERANCE = 0.005  # Tolerance for border detection in degrees for EPSG 4326

LEAFLET_CONFIG = {
    "DEFAULT_CENTER": (50.08178260774763, 14.432086500224534),
    "DEFAULT_ZOOM": 5,
    "RESET_VIEW": False,
    "NO_GLOBALS": False,
    "MIN_ZOOM": 4,
    "MAX_ZOOM": 22,
    "PLUGINS": {
        "draw": {
            "css": "lib/leaflet-draw/leaflet.draw.min.css",
            "js": "lib/leaflet-draw/leaflet.draw.min.js",
            "auto-include": True,
        },
        "forms": {"auto-include": True},
        "spin": {
            "js": ["lib/spin/spin.min.js", "lib/leaflet-spin/leaflet.spin.min.js"],
            "auto-include": True,
        },
    },
}

TOMSELECT = {
    "DEFAULT_CSS_FRAMEWORK": "bootstrap5",
    "DEFAULT_CONFIG": {
        "highlight": True,
        "placeholder": "------",
        "open_on_focus": True,
        "preload": "focus",
    },
    "PLUGINS": {
        "clear_button": {"title": "Clear Selection", "class_name": "clear-button"},
    },
    "ENABLE_LOGGING": False,
}

# Number of items to display per page in review dashboard
REVIEW_DASHBOARD_PAGE_SIZE = 20

# Body-size limit for the bulk import endpoints only. The global
# DATA_UPLOAD_MAX_MEMORY_SIZE stays at Django's default; operator imports
# legitimately exceed it (a single Norway NUTS-0 geometry is ~3.2 MB), and the
# import views enforce this via maps.import_common.ImportJSONParser.
IMPORT_API_MAX_BODY_SIZE = 25 * 1024 * 1024
