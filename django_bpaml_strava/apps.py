from django.apps import AppConfig


class DjangoBpamlStravaConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'django_bpaml_strava'

    def ready(self):
        from django_bpaml_strava import signals  # noqa: F401 connects signal receivers
