from django.apps import AppConfig


class ZAppsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "z_apps"
    verbose_name = "Zinwe member apps"

    def ready(self) -> None:
        # Parse ZINWE_REVIEW_LOGINS once at start-up, so a bad entry is logged then (and never crashes, core §4.1.1).
        from .review import review_logins

        try:
            review_logins()
        except Exception:  # noqa: BLE001 -- a broken setting must never stop the API from starting
            import logging

            logging.getLogger("zinwe.member_review").exception("ZINWE_REVIEW_LOGINS could not be read")
