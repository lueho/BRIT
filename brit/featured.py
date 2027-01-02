"""Public home-page cards in the installed applications' display order."""

from utils.apps import app_contributions


def get_featured_destinations():
    return app_contributions("featured_destinations")
