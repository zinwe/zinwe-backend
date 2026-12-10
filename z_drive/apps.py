from django.apps import AppConfig


class ZDriveConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "z_drive"
    verbose_name = "Zinwe Google Drive"

    def ready(self) -> None:
        # v18 §3.4: Google tokens, auth codes and upload session URLs never reach a log line, whichever logger or
        # handler writes it (uvicorn's access log is configured after Django starts, so a handler filter alone would
        # miss it): the redaction runs on every log record as it is made.
        from .logredact import install

        install()
