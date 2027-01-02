"""Fresh-process installation checks must never connect to the main test DB."""

from brit.settings.testrunner import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
