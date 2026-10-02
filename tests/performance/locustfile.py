"""Paced workflows. Run through tests.performance.run so sessions and data are validated."""

import itertools
import json
import os
import random
import time
from pathlib import Path
from urllib.parse import urlsplit

import gevent
from locust import HttpUser, between, events, task
from locust.clients import HttpSession
from locust.exception import StopUser

_accounts = None


@events.test_start.add_listener
def initialize_accounts(environment, **kwargs):
    global _accounts
    data = json.loads(Path(os.environ["PERF_SESSIONS"]).read_text())
    _accounts = iter(data)


class GovticUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        try:
            self.account = next(_accounts)
        except StopIteration:
            self.environment.process_exit_code = 2
            raise StopUser() from None
        self.client.cookies.update(self.account["cookies"])
        self.client.headers.update(
            {
                "Referer": self.host + "/manage/governance/overview/",
                "X-CSRFToken": self.account["cookies"]["csrftoken"],
            }
        )
        self.public = HttpSession(self.host, self.environment.events.request, self)
        self.sequence = itertools.count()
        self.last_report = 0.0
        self.report_url = None
        self.random = random.Random(self.account["username"])
        # Sessions were authenticated before snapshotting. Every private
        # operation validates its response, including unexpected login redirects.

    def read(self, path, name):
        # Pages may redirect to add the institutional context querystring; the final path must match.
        with self.client.get(path, name=name, catch_response=True, timeout=60) as response:
            if (
                response.status_code != 200
                or urlsplit(response.url).path != path
                or "text/html" not in response.headers.get("Content-Type", "")
                or b"</html>" not in response.content
            ):
                response.failure(f"Invalid page: HTTP {response.status_code}")

    @task(70)
    def authenticated_read(self):
        project = self.account["project"]
        path, name = self.random.choice(
            [
                ("/manage/governance/overview/", "read/dashboard"),
                ("/manage/tasks/", "read/tasks"),
                ("/manage/portfolio/projects/", "read/projects"),
                (f"/manage/portfolio/projects/{project}/views/gantt/", "read/gantt"),
                (f"/manage/portfolio/projects/{project}/views/kanban/", "read/kanban"),
                ("/manage/portfolio/services/", "read/services"),
                ("/manage/portfolio/processes/", "read/processes"),
            ]
        )
        self.read(path, name)

    @task(15)
    def write_comment(self):
        token = f"perf-{self.account['username']}-{os.environ['PERF_RUN_ID']}-{next(self.sequence)}"
        path = f"/manage/tasks/{self.account['task']}/"
        with self.client.post(
            path + "comment/",
            data={"body": token},
            name="write/comment",
            catch_response=True,
            allow_redirects=False,
            timeout=60,
        ) as response:
            if response.status_code != 302 or urlsplit(response.headers.get("Location", "")).path != path:
                response.failure(f"Comment rejected: HTTP {response.status_code}")
        # Content verification is a separate read, excluded from the write latency.
        with self.client.get(path, name="verify/comment", catch_response=True, timeout=60) as response:
            if response.status_code != 200 or token not in response.text:
                response.failure("Comment not persisted or not visible")

    @task(10)
    def public_read(self):
        path = self.random.choice(["/", "/services/", "/processes/"])
        with self.public.get(path, name="read/public" + path, catch_response=True, timeout=60) as response:
            if (
                response.status_code != 200
                or urlsplit(response.url).path != path
                or b"</html>" not in response.content
            ):
                response.failure(f"Invalid public page: HTTP {response.status_code}")

    @task(5)
    def report(self):
        # The application admits five newly generated exports per user per ten
        # minutes. Keep the 5% report mix by re-downloading an existing report
        # between generations, rather than treating admission control as load.
        if self.report_url and time.perf_counter() - self.last_report < 125:
            with self.client.get(
                self.report_url, name="report/contracts-download", catch_response=True, timeout=60
            ) as response:
                if (
                    response.status_code != 200
                    or "text/csv" not in response.headers.get("Content-Type", "")
                    or b"PERF-" not in response.content
                ):
                    response.failure("Previously generated report is unavailable")
            return
        started = time.perf_counter()
        error = None
        size = 0
        try:
            response = self.client.post(
                "/manage/operation/exports/create/CSV/",
                name="report-http/submit",
                allow_redirects=False,
                timeout=60,
            )
            location = response.headers.get("Location", "")
            if response.status_code != 302 or not location.startswith("/manage/operation/exports/"):
                raise ValueError(f"Report submission: HTTP {response.status_code}")
            location = urlsplit(location).path
            self.last_report = started
            while time.perf_counter() - started < 60:
                page = self.client.get(location, name="report-http/poll", timeout=60)
                if page.status_code != 200 or "data-error-message" in page.text:
                    raise ValueError("Report generation failed")
                if location + "download/" in page.text:
                    result = self.client.get(location + "download/", name="report-http/download", timeout=60)
                    if (
                        result.status_code != 200
                        or "text/csv" not in result.headers.get("Content-Type", "")
                        or b"PERF-" not in result.content
                    ):
                        raise ValueError("Report file missing expected contract data")
                    self.report_url = location + "download/"
                    size = len(result.content)
                    break
                gevent.sleep(0.5)
            else:
                raise TimeoutError("Report did not finish within 60 seconds")
        except Exception as exc:
            error = exc
        self.environment.events.request.fire(
            request_type="WORKFLOW",
            name="report/contracts-csv",
            response_time=(time.perf_counter() - started) * 1000,
            response_length=size,
            exception=error,
            context={},
        )
