from __future__ import annotations

from collections.abc import Callable
from typing import Any

JobHandler = Callable[[dict[str, Any]], dict[str, Any] | None]
handlers: dict[str, JobHandler] = {}


def job_handler(name: str):
    def decorator(function: JobHandler) -> JobHandler:
        if name in handlers:
            raise RuntimeError(f"Handler already registered for {name}")
        handlers[name] = function
        return function

    return decorator


def load_handlers() -> None:
    from compliance import jobs as compliance_jobs  # noqa: F401
    from governance import jobs as governance_jobs  # noqa: F401
    from integrations import jobs as integration_jobs  # noqa: F401
    from integrations import release_transport  # noqa: F401
    from work import jobs as work_jobs  # noqa: F401
