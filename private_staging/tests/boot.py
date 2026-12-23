"""Run the private WSGI startup check with synthetic inputs and no database."""

import os
import sys
from unittest.mock import patch

from private_staging import runtime
from private_staging.tests.test_runtime import fixture


def main():
    process = runtime.validate_environment(os.environ)
    spec, _, _, _, values = fixture(process)
    inputs = runtime.validate_values(process, spec["database_host"], values)
    with patch.object(runtime, "read_service", return_value=inputs):
        from django.conf import settings
        from django.urls import resolve

        from evalai.wsgi import application

        assert callable(application)
        assert resolve("/access/session").func.__name__ == "session"
        assert settings.DATABASES["default"]["USER"] == inputs[0]["username"]
        assert settings.SECRET_KEY == inputs[1]
        assert settings.SIMPLE_JWT["SIGNING_KEY"] == inputs[2]
        assert "challenges.aws_utils" not in sys.modules


if __name__ == "__main__":
    main()
