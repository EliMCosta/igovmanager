from copy import deepcopy
from pathlib import Path

from tests.settings.acceptance import *  # noqa: F403

TESTBED_MODE = True

# The default catalogue in this stack is fictional; do not attribute it as official SCF content.
TEMPLATES = deepcopy(TEMPLATES)  # noqa: F405
TEMPLATES[0]["DIRS"].insert(0, str(Path(__file__).resolve().parents[1] / "support" / "testbed_templates"))
LANGUAGE_CODE = "pt-br"

# The tester stack is served over HTTPS by Caddy (compose.testbed.yml). DJANGO_DEBUG=true
# only keeps acceptance mode out of the production checks; the cookies still need HTTPS.
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 86_400

# Disabled demonstration executor: never dispatched or resolved by the dataset.
RELEASE_ALLOWED_ORIGINS = {"https://executor.example.invalid"}

# Font subsetting is an implementation detail of the seeded PDF reports.
LOGGING = {  # noqa: F405
    **LOGGING,  # noqa: F405
    "loggers": {**LOGGING.get("loggers", {}), "fontTools": {"level": "WARNING"}},  # noqa: F405
}
