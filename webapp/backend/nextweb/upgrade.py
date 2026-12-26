"""Settings that the supported Django and dj-rest-auth need."""

from copy import deepcopy


def adapt(settings):
    """Change EvalAI's own settings, given as the globals() of their module."""
    settings["ROOT_URLCONF"] = "nextweb.urls"
    settings["INSTALLED_APPS"] = [
        name.replace("rest_auth", "dj_rest_auth")
        for name in settings["INSTALLED_APPS"]
    ] + ["nextweb.apps.NextWebConfig"]
    settings["MIDDLEWARE"] = [
        *settings["MIDDLEWARE"],
        "allauth.account.middleware.AccountMiddleware",
    ]
    settings["DEFAULT_AUTO_FIELD"] = "django.db.models.AutoField"
    # Keep the existing token contract.
    settings["REST_AUTH"] = {
        **settings["REST_AUTH_SERIALIZERS"],
        "PASSWORD_RESET_SERIALIZER": "nextweb.mail.SiteResetSerializer",
        "OLD_PASSWORD_FIELD_ENABLED": True,
        "SESSION_LOGIN": False,
    }
    settings["REST_FRAMEWORK"] = {
        **deepcopy(settings["REST_FRAMEWORK"]),
        "DEFAULT_SCHEMA_CLASS": "nextweb.api_docs.BrowserSchema",
    }
    settings["SPECTACULAR_SETTINGS"] = {
        **settings["DRF_SPECTACULAR_SETTINGS"],
        "POSTPROCESSING_HOOKS": [
            "drf_spectacular.hooks.postprocess_schema_enums",
            "nextweb.api_docs.action_names",
        ],
    }
    settings["ACCOUNT_SIGNUP_FIELDS"] = [
        "username*",
        "email*",
        "password1*",
        "password2*",
    ]
    settings.pop("ACCOUNT_EMAIL_REQUIRED", None)
    # The page that a link opens confirms the address, not a mail scanner's GET.
    settings["ACCOUNT_CONFIRM_EMAIL_ON_GET"] = False
    settings["ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS"] = 3
