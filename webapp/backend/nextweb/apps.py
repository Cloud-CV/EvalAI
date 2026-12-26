from django.apps import AppConfig
from django.conf import settings
from django.db.models.signals import post_save, pre_save


class NextWebConfig(AppConfig):
    name = "nextweb"

    def ready(self):
        from django.contrib.auth import get_user_model

        from .session import revoke_credentials

        if (
            getattr(settings, "NEXTWEB_LOCAL_EVALUATOR", False)
            and settings.TEST
        ):
            from challenges import models

            # In local mode the ElasticMQ worker is already running. Model
            # changes must never provision or scale cloud resources.
            for hook in (
                models.create_eks_cluster_or_ec2_for_challenge,
                models.sync_eks_nodegroup_config_for_challenge,
                models.update_sqs_retention_period_for_challenge,
                models.handle_end_date_change_for_challenge,
            ):
                post_save.disconnect(hook, sender=models.Challenge)
        pre_save.connect(
            revoke_credentials,
            sender=get_user_model(),
            dispatch_uid="nextweb.revoke_credentials",
        )
