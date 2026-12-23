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

        # v18 §3.3 "account deleted": every delete path revokes the Google grant before the cascade removes the
        # encrypted tokens, not only z_adminapi `delete_customer` (which calls it first; it runs once per delete).
        from django.contrib.auth import get_user_model
        from django.db.models.signals import pre_delete

        from .tokens import revoke_on_user_delete

        pre_delete.connect(revoke_on_user_delete, sender=get_user_model(), dispatch_uid="z_drive.revoke_on_user_delete")
