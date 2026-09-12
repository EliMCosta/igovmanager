from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.utils.translation import gettext

JobHandler = Callable[[dict[str, Any]], dict[str, Any] | None]
handlers: dict[str, JobHandler] = {}


def job_handler(name: str):
    def decorator(function: JobHandler) -> JobHandler:
        if name in handlers:
            raise RuntimeError(gettext("Handler already registered for {value0}").format(value0=f"{name}"))

        @wraps(function)
        def localized_handler(payload):
            from core.localization import organization_locale, snapshot_locale

            context = snapshot_locale(payload["_locale"]) if "_locale" in payload else organization_locale()
            with context:
                return function(payload)

        handlers[name] = localized_handler
        return localized_handler

    return decorator


def load_handlers() -> None:
    from compliance import jobs as compliance_jobs  # noqa: F401
    from governance import jobs as governance_jobs  # noqa: F401
    from integrations import jobs as integration_jobs  # noqa: F401
    from integrations import release_transport  # noqa: F401
    from work import jobs as work_jobs  # noqa: F401
