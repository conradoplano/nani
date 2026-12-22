"""
Everything that changes data, shared by the web pages (views.py) and the assistant tools
(connect/tools.py), so both follow the same rules, save the same way and send the same emails.

Input is validated by the forms in forms.py: the functions here take a form that is already valid.
`base_url` is the address of the app for links in emails (see notify.site_url).
"""
import logging

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.models import User

from . import engine, notify
from .forms import AdjustmentForm, BulkPlanForm
from .models import Adjustment, Day, Trip, Vacation

logger = logging.getLogger(__name__)


def notify_users(users, subject, body):
    recipients = [u.email for u in users if u.email]
    if not recipients:
        return
    try:
        send_mail(f"[{settings.SITE_NAME}] {subject}", body, settings.DEFAULT_FROM_EMAIL, recipients)
    except Exception:  # A notification must never break the request.
        logger.exception("Could not send notification %r", subject)


def _parents():
    return User.objects.filter(role=User.Role.PARENT, is_active=True)


def _save_tracked(form, user):
    """Saves a form of a model that remembers who changed it last."""
    item = form.save(commit=False)
    item.updated_by = user
    item.save()
    return item


# --- days -----------------------------------------------------------------


def _store_day(record, user):
    """Saves the day, or removes its row when it says nothing beyond the normal schedule."""
    if record.is_blank:
        if record.pk:
            record.delete()
    else:
        record.updated_by = user
        record.save()


def save_day(form, user, base_url):
    """Saves a DayForm; emails the nanny if a parent changed the plan. Returns whether it did."""
    day = form.instance.date
    before = notify.snapshot(day, day)
    default_plan = engine.default_plan(engine.compute_days(day, day)[0])
    record = form.save(commit=False)
    # Don't store the default times, so later contract changes still apply to this day.
    if default_plan and (record.planned_start, record.planned_end) == default_plan:
        record.planned_start = record.planned_end = None
    _store_day(record, user)
    return notify.plan_changed(user, before, base_url)


@transaction.atomic
def confirm_days(infos, user):
    """Enters the planned times as the times worked, for days that `can_confirm`."""
    for info in infos:
        record = info.record or Day(date=info.date)
        record.actual_start, record.actual_end = info.planned
        record.updated_by = user
        record.save()


# --- plan (parents) -------------------------------------------------------


def plan_days(form, user, base_url):
    """Applies a BulkPlanForm. Returns the dates changed and whether the nanny was emailed."""
    data = form.cleaned_data
    before = notify.snapshot(data["start"], data["end"])
    changed = _apply_plan(data, user)
    return changed, notify.plan_changed(user, before, base_url)


@transaction.atomic
def _apply_plan(data, user):
    """Apply a bulk plan to every matching day. Logged times are kept."""
    action = data["action"]
    changed = []
    for info in engine.compute_days(data["start"], data["end"]):
        if info.contract is None:
            continue
        if not data["include_weekends"] and info.date.weekday() not in info.contract.workday_numbers:
            continue
        record = info.record or Day(date=info.date)
        if action == BulkPlanForm.NOT_NEEDED:
            record.kind = Day.Kind.NOT_NEEDED
            record.planned_start = record.planned_end = None
        elif action == BulkPlanForm.TIMES:
            record.kind = Day.Kind.REGULAR
            record.planned_start, record.planned_end = data["planned_start"], data["planned_end"]
        else:
            record.kind = Day.Kind.REGULAR
            record.planned_start = record.planned_end = None
        if data["note"] or action == BulkPlanForm.RESET:
            record.note = data["note"]
        _store_day(record, user)
        changed.append(info.date)
    return changed


def add_holiday(form, user, base_url):
    """Saves a HolidayForm. Returns the holiday and whether the nanny was emailed."""
    day = form.cleaned_data["date"]
    before = notify.snapshot(day, day)
    holiday = form.save()
    return holiday, notify.plan_changed(user, before, base_url)


def remove_holiday(holiday, user, base_url):
    before = notify.snapshot(holiday.date, holiday.date)
    holiday.delete()
    return notify.plan_changed(user, before, base_url)


# --- evenings, overnights and trips ---------------------------------------


def save_extra(form, user):
    return _save_tracked(form, user)


def save_trip(form, user):
    return _save_tracked(form, user)


def usual_trips(limit=30):
    """Earlier trip purposes, the most frequent first, each with the km of its latest trip."""
    seen = {}
    for trip in Trip.objects.order_by("-date", "-id").only("purpose", "km")[:1000]:
        key = trip.purpose.strip().lower()
        if key in seen:
            seen[key]["count"] += 1
        else:
            seen[key] = {"purpose": trip.purpose.strip(), "km": trip.km, "count": 1}
    ranked = sorted(seen.values(), key=lambda s: -s["count"])  # stable: equally frequent stay most recent first
    return ranked[:limit]


# --- vacation -------------------------------------------------------------


def add_vacation(form, user, base_url):
    """Saves a VacationForm: approved straight away from a parent, a request (emailed to the
    parents) from the nanny."""
    vac = form.save(commit=False)
    vac.requested_by = user
    if user.is_parent:
        vac.status = Vacation.Status.APPROVED
        vac.decided_by = user
        vac.decided_at = timezone.now()
    vac.save()
    if vac.status == Vacation.Status.PENDING:
        days = engine.vacation_workdays(vac.start_date, vac.end_date)
        notify_users(
            _parents(),
            "Vacation request",
            f"{user} asked for vacation from {vac.start_date:%d.%m.%Y} to {vac.end_date:%d.%m.%Y} "
            f"({days} working days).\n\n{vac.note}\n\n{base_url}{reverse('schedule:vacation')}",
        )
    return vac


def decide_vacation(vac, user, approve):
    """A parent approves or declines; whoever asked gets an email."""
    if not user.is_parent:
        raise PermissionDenied
    vac.status = Vacation.Status.APPROVED if approve else Vacation.Status.REJECTED
    vac.decided_by = user
    vac.decided_at = timezone.now()
    vac.save()
    if vac.requested_by and vac.requested_by != user:
        notify_users(
            [vac.requested_by],
            f"Vacation {vac.get_status_display().lower()}",
            f"Your vacation from {vac.start_date:%d.%m.%Y} to {vac.end_date:%d.%m.%Y} "
            f"was {vac.get_status_display().lower()} by {user}.",
        )


def remove_vacation(vac, user):
    """Parents can remove any vacation, the nanny only their own request while it's undecided."""
    own_pending = vac.requested_by_id == user.pk and vac.status == Vacation.Status.PENDING
    if not (user.is_parent or own_pending):
        raise PermissionDenied
    vac.delete()


# --- time account ---------------------------------------------------------


def add_adjustment(form, user):
    """Saves an AdjustmentForm: hours paid out, or a correction."""
    return Adjustment.objects.create(
        date=form.cleaned_data["date"],
        minutes=form.minutes,
        paid_out=form.cleaned_data["kind"] == AdjustmentForm.PAYOUT,
        note=form.cleaned_data["note"],
        created_by=user,
    )
