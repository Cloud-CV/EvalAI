import os

from celery import Celery
from django.conf import settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")

app = Celery(broker=settings.CELERY_BROKER_URL)
# Reads every Django setting that starts with CELERY_ as the Celery setting
# of the same name in lowercase: CELERY_TASK_ACKS_LATE is task_acks_late.
# Celery ignores a name it does not know, so a setting spelled any other way
# has no effect.
app.config_from_object("django.conf:settings", namespace="CELERY")

celery_queue_name = os.environ.get("CELERY_QUEUE_NAME")
if settings.DEBUG:
    app.conf.task_default_queue = "celery_dev"
elif celery_queue_name:
    app.conf.task_default_queue = celery_queue_name

app.autodiscover_tasks(lambda: settings.INSTALLED_APPS)

if __name__ == "__main__":
    app.start()
