from tests.settings.acceptance import *  # noqa: F403

# The tester stack is served over HTTPS by Caddy (compose.testbed.yml). DJANGO_DEBUG=true
# only keeps acceptance mode out of the production checks; the cookies still need HTTPS.
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 86_400
