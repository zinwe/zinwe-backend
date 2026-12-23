from django.apps import AppConfig


class ZMainConfig(AppConfig):
    """Generic, cross-cutting APIs such as health checks (user-facing name: z-main)."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "z_main"
    verbose_name = "Main"

    def ready(self) -> None:
        from . import checks  # noqa: F401  (v2.0 LEGAL-06: the legal version dates, z_main/checks.py)
