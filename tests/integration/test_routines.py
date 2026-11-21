"""Calendar, recovery and the shared planning execution boundary."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import Role
from work import routines
from work.models import RoutineOccurrence, RoutineSchedule, Task

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


@pytest.mark.parametrize(
    "frequency,anchor,until,expected",
    [
        (
            "MONTHLY",
            date(2024, 1, 31),
            date(2024, 4, 30),
            [date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 31), date(2024, 4, 30)],
        ),
        (
            "YEARLY",
            date(2024, 2, 29),
            date(2028, 3, 1),
            [date(2024, 2, 29), date(2025, 2, 28), date(2026, 2, 28), date(2027, 2, 28), date(2028, 2, 29)],
        ),
        (
            "WEEKLY",
            date(2024, 1, 1),
            date(2024, 1, 14),
            [date(2024, 1, 1), date(2024, 1, 3), date(2024, 1, 8), date(2024, 1, 10)],
        ),
    ],
)
def test_calendar_clamping(frequency, anchor, until, expected):
    schedule = RoutineSchedule(
        start_date=anchor, effective_from=anchor, frequency=frequency, interval=1, weekdays=[0, 2]
    )
    assert list(routines.calendar_dates(schedule, anchor, until)) == expected


@pytest.fixture
def routine_setup(unit, user_factory):
    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    routine = routines.save_routine(
        actor,
        {"title": "Daily verification", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={
            "effective_from": today - timedelta(days=5),
            "start_date": today - timedelta(days=5),
            "frequency": "DAILY",
            "interval": 1,
            "due_after_days": 2,
        },
    )
    return actor, routine


def test_backfill_batch_idempotence_and_uniqueness(routine_setup):
    actor, routine = routine_setup
    assert routines.preview(routine)["pending"] == 6
    assert routines.generate(routine.pk)["generated"] == 0
    routine = routines.change_state(actor, routine, "activate")
    assert routines.generate(routine.pk, limit=2) == {"generated": 2, "pending": True}
    assert routines.generate(routine.pk, limit=100) == {"generated": 4, "pending": False}
    assert routines.generate(routine.pk)["generated"] == 0
    assert routine.occurrences.count() == 6
    occurrence = routine.occurrences.first()
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        RoutineOccurrence.objects.filter(pk=occurrence.pk).update(nominal_date=date(2000, 1, 1))
    assert occurrence.task.origin == "RECURRING"
    assert occurrence.task.due_date == occurrence.nominal_date + timedelta(days=2)
    with pytest.raises(IntegrityError), transaction.atomic():
        RoutineOccurrence.objects.create(
            routine=routine,
            schedule=occurrence.schedule,
            nominal_date=occurrence.nominal_date,
            task=occurrence.task,
        )


def test_pause_future_versions_and_recovery(routine_setup):
    actor, routine = routine_setup
    today = timezone.localdate()
    routine = routines.change_state(actor, routine, "activate")
    routine = routines.change_state(actor, routine, "pause", reason="Maintenance")
    assert routines.generate(routine.pk)["generated"] == 5
    assert not routine.occurrences.filter(nominal_date=today).exists()
    routine = routines.change_state(actor, routine, "resume")
    assert routines.generate(routine.pk)["generated"] == 0
    routine = routines.save_routine(
        actor,
        {},
        routine=routine,
        schedule_values={
            "effective_from": today + timedelta(days=2),
            "start_date": today + timedelta(days=2),
            "frequency": "DAILY",
            "interval": 2,
        },
    )
    with patch("work.routines.today_for", return_value=today + timedelta(days=5)):
        assert routines.generate(routine.pk)["generated"] == 3
    dates = list(routine.occurrences.values_list("nominal_date", flat=True))
    assert today + timedelta(days=1) in dates
    assert today + timedelta(days=2) in dates
    assert today + timedelta(days=3) not in dates
    schedule = routine.schedules.first()
    with pytest.raises(ValidationError, match="history"):
        schedule.save()


def test_failed_batch_rolls_back_tasks_and_cursor(routine_setup):
    from work.services import create_task

    actor, routine = routine_setup
    routines.change_state(actor, routine, "activate")
    calls = 0

    def failing(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValidationError("Assignment unavailable")
        return create_task(**kwargs)

    with patch("work.services.create_task", side_effect=failing):
        assert routines.generate_all(routine.pk)["failures"] == 1
    routine.refresh_from_db()
    assert routine.processed_through is None
    assert routine.last_error == "Assignment unavailable"
    assert not routine.occurrences.exists()
    assert not Task.objects.filter(origin="RECURRING").exists()
    assert routines.generate_all(routine.pk)["generated"] == 6


def test_routine_api_and_html(client, routine_setup):
    actor, routine = routine_setup
    client.force_login(actor)
    for url in (
        "/manage/tasks/routines/",
        f"/manage/tasks/routines/{routine.pk}/",
        "/api/v1/tasks/routines/",
        f"/api/v1/tasks/routines/{routine.pk}/preview/",
    ):
        response = client.get(url)
        assert response.status_code == 200, (url, response.content[:500])
    response = client.post(
        f"/api/v1/tasks/routines/{routine.pk}/activate/", {}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    response = client.patch(
        f"/api/v1/tasks/routines/{routine.pk}/",
        {"schedule": {"frequency": "DAILY"}},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "effective_from" in response.json()["error"]["detail"]["schedule"]


def test_routine_api_never_discloses_another_unit(client, routine_setup, user_factory, other_unit):
    _actor, routine = routine_setup
    outsider = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    client.force_login(outsider)
    response = client.get("/api/v1/tasks/routines/")
    assert response.status_code == 200
    assert str(routine.pk) not in response.content.decode()
    for suffix in ("", "preview/", "occurrences/"):
        assert client.get(f"/api/v1/tasks/routines/{routine.pk}/{suffix}").status_code == 404


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_generation_serializes(routine_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    actor, routine = routine_setup
    routines.change_state(actor, routine, "activate")
    barrier = Barrier(2)

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return routines.generate(routine.pk)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: worker(), range(2)))
    assert sum(row["generated"] for row in outcomes) == 6
    assert routine.occurrences.count() == 6


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_routine_commands_lock_the_task_graph_before_the_routine(routine_setup):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    actor, routine = routine_setup
    # Linking a routine to a plan action takes graph -> routine row: the routine's own commands
    # follow that order, or a link and a generation each hold what the other waits for.
    with advisory_lock_before_rows("work_routine", GRAPH_LOCK):
        routines.save_routine(actor, {"title": "Daily check"}, routine=routine)
        routines.change_state(actor, routine, "activate")
        assert routines.generate(routine.pk)["generated"] == 6


def test_closing_a_draft_never_activates_generation(routine_setup):
    actor, routine = routine_setup
    routine = routines.change_state(actor, routine, "close", reason="Not adopted")
    assert routine.activated_at is None
    assert routines.generate(routine.pk) == {"generated": 0, "pending": False}
    assert routines.generate_all(routine.pk)["generated"] == 0
    assert not routine.occurrences.exists()


def test_pause_keeps_emitted_obligations_in_period_totals(routine_setup):
    actor, routine = routine_setup
    routine = routines.change_state(actor, routine, "activate")
    routines.generate(routine.pk)
    routine = routines.change_state(actor, routine, "pause", reason="Pause after daily issuance")
    today = timezone.localdate()
    totals = routines.occurrence_summary(actor, routine, today - timedelta(days=5), today)
    assert totals["expected"] == totals["generated"] == 6


def test_generation_skips_closed_and_up_to_date_routines(routine_setup):
    actor, routine = routine_setup
    routines.change_state(actor, routine, "activate")
    assert routines.generate_all(routine.pk)["generated"] == 6
    with patch("work.routines.generate") as generate:
        routines.generate_all(routine.pk)
        routines.change_state(actor, routine, "close", reason="Replaced")
        routines.generate_all(routine.pk)
    generate.assert_not_called()


def test_weekly_schedule_preselects_no_day_and_falls_back_to_the_start_weekday(client, unit, user_factory):
    from django.urls import reverse

    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    client.force_login(actor)
    page = client.get(reverse("management:routine-create")).content.decode()
    assert 'name="schedule-weekdays"' in page
    assert not [tag for tag in page.split("<input") if 'name="schedule-weekdays"' in tag and "checked" in tag]

    start = date(2026, 10, 7)  # a Wednesday
    response = client.post(
        reverse("management:routine-create"),
        {
            "title": "Weekly backup check",
            "unit": unit.pk,
            "owner": actor.pk,
            "assignee": actor.pk,
            "priority": "NORMAL",
            "time_zone": "America/Sao_Paulo",
            "schedule-effective_from": start,
            "schedule-start_date": start,
            "schedule-frequency": "WEEKLY",
            "schedule-interval": 1,
            "schedule-due_after_days": 0,
        },
        follow=True,
    )
    assert "Routine created." in response.content.decode()
    assert RoutineSchedule.objects.get(routine__title="Weekly backup check").weekdays == [start.weekday()]


def test_routine_people_pickers_offer_who_can_own_and_work_the_tasks(unit, user_factory):
    from work.routine_views import RoutineForm

    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    reader, technical = user_factory(role=Role.VIEWER, unit=unit), user_factory(superuser=True)
    form = RoutineForm(actor=actor)
    for name in ("owner", "assignee"):
        people = set(form.fields[name].queryset)
        assert actor in people and not {reader, technical} & people


def test_occurrence_task_names_its_routine_and_date(client, routine_setup):
    from django.urls import reverse
    from django.utils.formats import date_format

    actor, routine = routine_setup
    routine = routines.change_state(actor, routine, "activate")
    routines.generate(routine.pk)
    occurrence = routine.occurrences.first()
    client.force_login(actor)
    page = client.get(reverse("management:task-detail", args=[occurrence.task_id]))
    nominal = date_format(occurrence.nominal_date, "SHORT_DATE_FORMAT")
    assert page.context["provenance"] == {
        "label": f"Routine {routine.title} · occurrence of {nominal}",
        "url": reverse("management:routine-detail", args=[routine.pk]),
    }
    assert "every 1 day" in client.get(reverse("management:routine-detail", args=[routine.pk])).text


@pytest.mark.locale("pt-br")
def test_a_generation_error_reads_in_the_reader_language_and_its_owner_generates_again(client, routine_setup):
    from django.urls import reverse
    from django.utils import translation

    actor, routine = routine_setup
    routines.change_state(actor, routine, "activate")
    # The worker runs in the source language; the reader is told in theirs (R3-PROC-08).
    with translation.override("en"), patch("work.routines.generate", side_effect=RuntimeError("crash")):
        assert routines.generate_all(routine.pk)["failures"] == 1
    routine.refresh_from_db()
    assert routine.last_error == "Generation failed. Review permissions and the processing log."
    url = reverse("management:routine-detail", args=[routine.pk])
    client.force_login(actor)
    page = client.get(url).text
    assert "Falha na geração. Revise as permissões e o registro de processamento." in page
    assert 'class="ui-alert ui-alert-danger' in page and 'value="generate"' in page
    # A retry made in the owner's language still stores the worker's text (the API shows it).
    with patch("work.routines.generate", side_effect=RuntimeError("crash")):
        response = client.post(url, {"operation": "generate"}, follow=True)
    routine.refresh_from_db()
    assert routine.last_error == "Generation failed. Review permissions and the processing log."
    assert "Falha na geração" in response.text
    response = client.post(url, {"operation": "generate"}, follow=True)
    routine.refresh_from_db()
    assert routine.last_error == "" and routine.occurrences.count() == 6
    assert "6 ocorrências geradas." in response.text and 'value="generate"' not in response.text


@pytest.mark.parametrize(
    "field,value,limit", [("interval", 2_000_000_000, 1000), ("due_after_days", 3_000_000, 3650)]
)
def test_schedule_interval_and_days_to_complete_are_bounded(unit, user_factory, field, value, limit):
    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    schedule = {"effective_from": today, "start_date": today, "frequency": "DAILY", "interval": 1}
    values = {"title": "Typo", "unit": unit, "owner": actor, "assignee": actor}
    with pytest.raises(ValidationError, match=f"less than or equal to {limit}"):
        routines.save_routine(actor, values, schedule_values={**schedule, field: value})
    routines.save_routine(actor, values, schedule_values={**schedule, field: limit})


def test_generate_all_and_generate_skip_closed_routine_after_owner_deactivation(routine_setup):
    actor, routine = routine_setup
    routine = routines.change_state(actor, routine, "activate")
    routine = routines.change_state(actor, routine, "close", reason="Discontinued before generation")
    actor.is_active = False
    actor.save(update_fields=["is_active"])
    assert routines.generate_all(routine.pk) == {"generated": 0, "pending": 0, "failures": 0}
    assert routines.generate(routine.pk) == {"generated": 0, "pending": False}
    routine.refresh_from_db()
    assert routine.last_error == ""
    assert not routine.occurrences.exists()
