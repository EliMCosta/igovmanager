from __future__ import annotations

import logging

from .audit import audit_request_id


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        request_id = audit_request_id.get()
        record.request_id = str(request_id or "-")
        return True
