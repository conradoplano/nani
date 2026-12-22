"""
The tools an assistant can use through MCP, for the person who connected it: the nanny gets fewer
tools than a parent, and never sees pay, exactly like in the app.

Changes are validated by the app's own forms (schedule/forms.py) and made by the functions the web
pages use (schedule/services.py); figures come from schedule/engine.py. Nothing is decided or
calculated here. Results are plain JSON-like dicts with the words, durations and signs the app shows;
a ToolError is shown to the assistant as a failed call with its message.
"""
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.forms.models import model_to_dict
from django.utils import timezone

from schedule import engine, services
from schedule.engine import Status
from schedule.forms import AdjustmentForm, BulkPlanForm, DayForm, ExtraForm, HolidayForm, TripForm, VacationForm
from schedule.models import Adjustment, Contract, Day, Extra, Holiday, Trip, Vacation
from schedule.templatetags.nani import days as day_count
from schedule.templatetags.nani import hm, hm_signed, timespan

TOOLS = {}
MAX_DAYS = 100


class ToolError(Exception):
    """Something the assistant should tell the person, or correct and try again."""


@dataclass
class Context:
    user: object
    base_url: str


def tool(name, title, description, properties=None, required=(), read_only=False, destructive=False,
         idempotent=False, parents_only=False):
    def register(function):
        TOOLS[name] = {
            "function": function,
            "parents_only": parents_only,
            "spec": {
                "name": name,
                "title": title,
                "description": description,
                "inputSchema": {"type": "object", "properties": properties or {}, "required": list(required),
                                "additionalProperties": False},
                "annotations": {"title": title, "readOnlyHint": read_only, "destructiveHint": destructive,
                                "idempotentHint": idempotent, "openWorldHint": False},
            },
        }
        return function
    return register


def available(user):
    return [t for t in TOOLS.values() if user.is_parent or not t["parents_only"]]


def call(name, context, args):
    """Runs a tool. Raises KeyError for unknown tools and ToolError for bad input."""
    entry = TOOLS[name]
    if entry["parents_only"] and not context.user.is_parent:
        raise ToolError("Only the parents can do this.")
    return entry["function"](context, checked(entry["spec"]["inputSchema"], args))


# --- arguments -------------------------------------------------------------------------------


def date_arg(description):
    return {"type": "string", "format": "date", "description": f"{description} YYYY-MM-DD."}


def time_arg(description):
    return {"type": "string", "pattern": r"^\d{1,2}:\d{2}$", "description": f"{description} HH:MM, 24 h."}


MONTH = {"type": "string", "pattern": r"^\d{4}-\d{2}$", "description": "YYYY-MM. Default: this month."}
NOTE = {"type": "string", "maxLength": 200, "description": "Shown to the parents and the nanny."}


def parse(name, spec, value):
    """One argument as a Python value (dates and times too); ToolError if it isn't what the schema says."""
    kind = spec["type"]
    if kind == "array":
        if not isinstance(value, list):
            raise ToolError(f"{name} must be a list.")
        return [parse(name, spec["items"], v) for v in value]
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ToolError(f"{name} must be true or false.")
        return value
    if kind in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, int if kind == "integer" else (int, float)):
            raise ToolError(f"{name} must be a{'n' if kind == 'integer' else ''} {kind}.")
        return value if kind == "integer" else Decimal(str(value))
    if not isinstance(value, str):
        raise ToolError(f"{name} must be text.")
    value = value.strip()
    if "enum" in spec and value not in spec["enum"]:
        raise ToolError(f"{name} must be one of: {', '.join(spec['enum'])}.")
    if spec.get("format") == "date":
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            raise ToolError(f"{name} must be a date like 2026-10-05.")
    if spec.get("pattern") == MONTH["pattern"]:
        try:
            return datetime.strptime(value, "%Y-%m").date()
        except ValueError:
            raise ToolError(f"{name} must be a month like 2026-10.")
    if "pattern" in spec:
        try:
            return time(*map(int, value.split(":"))) if re.match(spec["pattern"], value) else time(99)
        except ValueError:
            raise ToolError(f"{name} must be a time like 15:30.")
    return value


def checked(schema, args):
    """The arguments as Python values. A misspelt or missing one is an error: ignoring it could change
    something other than what was asked. null counts as not given."""
    known = schema["properties"]
    unknown = [name for name in args if name not in known]
    if unknown:
        raise ToolError(f"Unknown argument: {', '.join(unknown)}. This tool takes: {', '.join(known) or 'nothing'}.")
    values = {name: parse(name, known[name], value) for name, value in args.items() if value is not None}
    missing = [name for name in schema["required"] if values.get(name) in (None, "")]
    if missing:
        raise ToolError(f"Missing: {', '.join(missing)}.")
    return values


def valid(form, names=None):
    """The form if it's valid; else a ToolError with its messages, using the tool's argument names."""
    if form.is_valid():
        return form
    names = names or {}
    raise ToolError(" ".join(
        ("" if field == "__all__" else f"{names.get(field, field)}: ") + " ".join(errors)
        for field, errors in form.errors.items()
    ))


def find(model, pk, name, where):
    item = model.objects.filter(pk=pk).first() if abs(pk) < 2 ** 63 else None
    if item is None:
        raise ToolError(f"There's no {name} with id {pk}. {where} lists them.")
    return item


def merged(instance, form_class, args, names):
    """The item's current values with the given ones on top, for a form that needs them all."""
    if not any(name in args for name in names):
        raise ToolError(f"Give at least one of: {', '.join(names)}.")
    fields = form_class.Meta.fields
    return model_to_dict(instance, fields) | {names[n]: args[n] for n in names if n in args}


# --- how things are described -----------------------------------------------------------------


def eur(value):
    return float(engine.money(value))


def when(day):
    return {"date": day.isoformat(), "weekday": f"{day:%A}"}


def engagement_info(context, extra, contract):
    info = {
        "engagement_id": extra.pk,
        "date": extra.date.isoformat(),
        "kind": extra.kind,
        "time": timespan((extra.start, extra.end)),
        "duration": hm(extra.minutes),
        "compensation": extra.settlement,
        "note": extra.note or None,
    }
    if contract is None:
        return info | {"warning": "No contract covers this day, so it doesn't count and isn't paid."}
    result = engine.evaluate_extra(extra, contract)
    info["added_to_time_account"] = hm(result.time_off_minutes) if result.time_off_minutes else None
    if context.user.is_parent:
        info["pay_eur"] = eur(result.amount)
    return info


def trip_info(trip):
    return {"trip_id": trip.pk, "date": trip.date.isoformat(), "purpose": trip.purpose, "km": float(trip.km)}


def vacation_info(vac):
    return {
        "vacation_id": vac.pk,
        "from_date": vac.start_date.isoformat(),
        "until_date": vac.end_date.isoformat(),
        "vacation_days_used": engine.vacation_workdays(vac.start_date, vac.end_date),
        "status": {"pending": "requested", "rejected": "declined"}.get(vac.status, vac.status),
        "requested_by": str(vac.requested_by) if vac.requested_by else None,
        "note": vac.note or None,
    }


def day_info(context, d, trips=()):
    """A day as its card and page show it."""
    change = d.delta if d.counted else d.projected_delta
    info = {
        **when(d.date),
        "status": d.status,
        "shown_as": d.holiday.name if d.holiday else d.label,
        "planned": timespan(d.planned) if d.planned and d.planned_minutes else None,
        "owed": hm(d.target),
        "worked": timespan(d.actual) if d.actual else None,
        "hours_counted": hm(d.worked) if d.counted else None,
        "needs_confirmation": d.needs_confirmation,
        "time_account_change": hm_signed(change),
        "expected_only": not d.counted,
        "break_minutes": d.record.break_minutes if d.record else None,
        "note": d.note or None,
        "engagements": [engagement_info(context, e.extra, d.contract) for e in d.extras],
        "trips": [trip_info(t) for t in trips],
    }
    if d.ytd is not None:
        info["ytd"] = hm_signed(d.ytd)
    if d.pending_vacation and not d.vacation:
        info["vacation_requested"] = True
    warnings = []
    if d.contract is None:
        warnings.append("No contract covers this day, so nothing on it counts.")
    elif d.logged and d.status in (Status.SICK, Status.NOT_NEEDED, Status.VACATION, Status.HOLIDAY):
        warnings.append(f"Worked times are entered on this day although it is “{Status.LABELS[d.status].lower()}”; they "
                        "count. If nobody worked, clear them with edit_day (clear: worked_times).")
    elif d.logged and d.is_future:
        warnings.append("Worked times are entered for a day that hasn't happened yet, and count already. Planned times are "
                        "changed with plan_days (parents).")
    if warnings:
        info["warning"] = " ".join(warnings)
    return info


def days_between(context, start, end):
    trips = {}
    for trip in Trip.objects.filter(date__range=(start, end)):
        trips.setdefault(trip.date, []).append(trip)
    days = engine.with_ytd(engine.compute_days(start, end))
    return days, [day_info(context, d, trips.get(d.date, ())) for d in days]


def one_day(context, day):
    return days_between(context, day, day)[1][0]


def current_balance():
    return hm_signed(engine.balance())


def schedule_info(contract):
    return {
        "from_date": contract.start_date.isoformat(),
        "until_date": contract.end_date.isoformat() if contract.end_date else None,
        "working_days": contract.workday_names,
        "times": timespan((contract.default_start, contract.default_end)),
        "hours_per_day": hm(contract.daily_minutes),
        "hours_per_week": hm(contract.weekly_minutes),
        "vacation_days_per_year": float(contract.vacation_days_per_year),
    }


def terms_info(contract):
    return schedule_info(contract) | {
        "nanny": str(contract.nanny) if contract.nanny else None,
        "monthly_salary_eur": eur(contract.monthly_salary),
        "hourly_rate_eur": eur(contract.hourly_rate),
        "night_flat_rate_eur": eur(contract.night_flat_rate),
        "night": timespan((contract.night_from, contract.night_until)),
        "mileage_eur_per_km": eur(contract.km_rate),
    }


def vacation_totals(year):
    s = engine.vacation_summary(year)
    return {"year": year, "allowance": day_count(s.entitlement), "booked": s.taken, "requested": s.pending,
            "left": day_count(s.remaining)}


# --- looking things up --------------------------------------------------------------------------


@tool("get_overview", "Get the overview",
      "Start here. Today's date and day, the normal schedule from the contract, the time account as of today, past "
      "days still to confirm, open vacation requests, and this year's vacation days. For parents also all contract "
      "terms with pay (contract terms can only be changed in the app, on the Admin page).",
      read_only=True, idempotent=True)
def get_overview(context, args):
    user, now, today = context.user, timezone.localtime(), timezone.localdate()
    contract = engine.contract_lookup()(today)
    overview = {
        "now": {**when(today), "time": f"{now:%H:%M}", "time_zone": timezone.get_current_timezone_name()},
        "you_are": {"name": user.get_full_name(), "role": "parent" if user.is_parent else "nanny"},
        "today": one_day(context, today),
        "normal_schedule": schedule_info(contract) if contract else None,
        "time_account": current_balance(),
        "days_to_confirm": [{**when(d.date), "planned": timespan(d.planned)} for d in engine.days_to_confirm()],
        "vacation_requests": [vacation_info(v) for v in Vacation.objects.filter(status=Vacation.Status.PENDING)],
        "vacation_days": vacation_totals(today.year),
    }
    if user.is_parent:
        overview["contract_terms"] = [terms_info(c) for c in Contract.objects.all()]
    if contract is None:
        overview["warning"] = "No contract covers today, so hours don't count. A parent can add one on the Admin page."
    return overview


@tool("get_days", "Get days",
      "The schedule day by day with planned and worked times, engagements and trips. Default: this week (Monday to "
      f"Sunday); at most {MAX_DAYS} days. For each day: `status` is work, off (not a working day), not_needed, sick, vacation, "
      "holiday or outside (no contract). `owed` are the contract hours. `worked` are the times entered, null if none; "
      "`hours_counted` is what counts (the plan if a past day has no times entered; breaks are taken off). "
      "`time_account_change` is the day's effect; if expected_only, it hasn't happened yet. `ytd` is where the "
      "time account stands since 1 January at the end of that day, counting the plan for future days; the real balance "
      "today is time_account in the overview.",
      {"from_date": date_arg("First day."), "until_date": date_arg("Last day. Default: the Sunday after from_date.")},
      read_only=True, idempotent=True)
def get_days(context, args):
    start = args.get("from_date") or engine.week_start(timezone.localdate())
    end = args.get("until_date") or engine.week_start(start) + timedelta(days=6)
    if end < start:
        raise ToolError("until_date is before from_date.")
    if (end - start).days >= MAX_DAYS:
        raise ToolError(f"Ask for at most {MAX_DAYS} days at a time.")
    days, infos = days_between(context, start, end)
    return {
        "from_date": start.isoformat(),
        "until_date": end.isoformat(),
        "days": infos,
        "totals": {
            "planned": hm(sum(d.planned_minutes for d in days)),
            "worked_so_far": hm(sum(d.worked for d in days if d.counted)),
            "time_account_change_so_far": hm_signed(sum(d.delta for d in days)),
        },
    }


@tool("get_month", "Get a month's hours and pay",
      "A month's hours, time account and pay, as on the Month page: use it for what to pay or how many sick, vacation "
      "or not-needed days there were. In a month that isn't over, contract hours and hours worked only cover the days so "
      "far. Pay is gross, before tax and social insurance; mileage is tax-free on top. Lists the adjustments of the "
      "time account with their adjustment_id.",
      {"month": MONTH}, read_only=True, idempotent=True, parents_only=True)
def get_month(context, args):
    first = args.get("month") or timezone.localdate()
    s = engine.month_summary(first.year, first.month)
    return {
        "month": f"{s.first:%Y-%m}",
        "month_is_over": not s.is_partial,
        "hours": {
            "planned_whole_month": hm(s.planned),
            "contract_hours_so_far": hm(s.target),
            "worked_so_far": hm(s.worked),
            "of_which_not_confirmed": hm(s.unconfirmed),
            "days_not_confirmed": [d.date.isoformat() for d in s.unconfirmed_days],
            "evenings_as_time_off": hm(s.time_off_credit),
            "adjustments": hm_signed(s.adjustment_minutes),
            "time_account_change": hm_signed(s.delta),
            "time_account_at_start": hm_signed(s.balance_start),
            "time_account_at_end": hm_signed(s.balance_end),
        },
        "days": {"vacation": s.vacation_days, "sick": s.sick_days, "not_needed": s.not_needed_days},
        "pay_eur": {
            "salary": eur(s.salary),
            "evenings_and_overnights": eur(s.extra_pay),
            "hours_paid_out": eur(s.payout_amount),
            "gross_pay": eur(s.gross_total),
            "mileage": eur(s.km_amount),
            "to_transfer_before_deductions": eur(s.total),
        },
        "engagements": [engagement_info(context, e.extra, d.contract) for d in s.days for e in d.extras],
        "km": float(s.km),
        "adjustments": [adjustment_info(a) for a in s.adjustments],
    }


# --- days ---------------------------------------------------------------------------------------


@tool("confirm_days", "Confirm days as planned",
      "Confirms that days were worked exactly as planned, by entering the planned times as worked times. Give the dates, "
      "or all_past=true for every past day still to confirm (get_overview lists them). Works for today and past "
      "scheduled days that have no worked times yet; the others are returned as skipped with the reason.",
      {"dates": {"type": "array", "items": {"type": "string", "format": "date"}, "description": "The days, YYYY-MM-DD."},
       "all_past": {"type": "boolean", "description": "Every past day still to confirm (not today)."}},
      idempotent=True)
def confirm_days(context, args):
    dates = sorted(set(args.get("dates") or []))
    if bool(dates) == bool(args.get("all_past")):
        raise ToolError("Give either dates or all_past=true.")
    infos = [engine.compute_days(d, d)[0] for d in dates] if dates else engine.days_to_confirm()
    ready = [d for d in infos if d.can_confirm]
    services.confirm_days(ready, context.user)
    return {
        "confirmed": [{**when(d.date), "worked": timespan(d.planned)} for d in ready],
        "skipped": [{**when(d.date), "reason": why_not_confirmable(d)} for d in infos if not d.can_confirm],
        "time_account": current_balance(),
    }


def why_not_confirmable(d):
    if d.contract is None:
        return "No contract covers this day."
    if d.is_future:
        return "It hasn't happened yet."
    if d.logged:
        return f"It already has worked times ({timespan(d.actual)})."
    return f"Nothing was scheduled: {Status.LABELS[d.status].lower()}."


@tool("edit_day", "Enter hours, sick or a note for a day",
      "Changes one day's entry. Only what you give changes, the rest stays. Use it for worked times that differ from the "
      "plan (worked_from and worked_until, always both; they replace earlier ones; if they match the plan use "
      "confirm_days), to mark a day as sick (or type=regular to undo it), and for the day's note. Not for evening or "
      "overnight engagements (add_engagement), vacation (add_vacation), or planned times and days without care "
      "(plan_days). A break is taken off automatically: 30 minutes when more than 6 hours were worked; give "
      "break_minutes only if it was different. If a parent marks today or a later day as sick, the nanny is emailed.",
      {
          "date": date_arg("The day."),
          "worked_from": time_arg("Start of the work."),
          "worked_until": time_arg("End of the work."),
          "break_minutes": {"type": "integer", "minimum": 0, "description": "The whole break; replaces the automatic one."},
          "type": {"type": "string", "enum": ["regular", "sick"], "description": "sick: the nanny was ill, nothing is owed."},
          "note": {**NOTE, "description": "Replaces the day's note. Shown to the parents and the nanny."},
          "clear": {"type": "array", "items": {"type": "string", "enum": ["worked_times", "break_minutes", "note"]},
                    "description": "Entries to delete. Without worked times, a past day counts as planned again."},
      },
      required=("date",), destructive=True, idempotent=True)
def edit_day(context, args):
    day, user = args["date"], context.user
    clear = set(args.get("clear") or [])
    changes = {"worked_from": "actual_start", "worked_until": "actual_end", "break_minutes": "break_minutes",
               "type": "kind", "note": "note"}
    if not clear and not any(name in args for name in changes):
        raise ToolError(f"Nothing to change: give at least one of {', '.join(changes)} or clear.")
    if ("worked_from" in args) != ("worked_until" in args):
        raise ToolError("Give both worked_from and worked_until.")
    both = [n for n in clear if ("worked_from" if n == "worked_times" else n) in args]
    if both:
        raise ToolError(f"{', '.join(both)}: either give a new value or clear it, not both.")

    record = Day.objects.filter(date=day).first() or Day(date=day)
    if record.kind == Day.Kind.NOT_NEEDED and "type" in args and not user.is_parent:
        raise ToolError("The parents marked this day as no care needed; only they can change that.")
    data = model_to_dict(record, DayForm.Meta.fields) | {changes[n]: args[n] for n in changes if n in args}
    if "worked_times" in clear:
        data["actual_start"] = data["actual_end"] = None
    if "break_minutes" in clear:
        data["break_minutes"] = None
    if "note" in clear:
        data["note"] = ""
    form = valid(DayForm(data, instance=record, is_parent=user.is_parent), {v: k for k, v in changes.items()})
    emailed = services.save_day(form, user, context.base_url)
    return {"day": one_day(context, day), "time_account": current_balance(), "nanny_emailed": emailed}


@tool("plan_days", "Change the plan",
      "Sets what the parents want for a day or a range of days, usually ahead. action: `not_needed` = no care needed "
      "(the hours stay owed, so they become minus hours to make up later; it's not the nanny's vacation); `times` = "
      "different planned times (needs planned_from and planned_until); `normal` = back to the contract's schedule, which "
      "also removes the day's note. Every action also replaces an earlier change of the plan and a sick mark on those "
      "days. Worked times already entered are kept. Only the contract's working days are changed, unless "
      "include_non_working_days is true (needed e.g. for a Saturday). Emails the nanny the days from today on whose "
      "plan changed. In the result, time_account is today's; days with expected_only change it once they are over.",
      {
          "from_date": date_arg("First day."),
          "until_date": date_arg("Last day. Default: from_date, i.e. one day."),
          "action": {"type": "string", "enum": ["not_needed", "times", "normal"]},
          "planned_from": time_arg("Only with action=times."),
          "planned_until": time_arg("Only with action=times."),
          "include_non_working_days": {"type": "boolean", "default": False},
          "note": {**NOTE, "description": "Put on every changed day, replacing its note. Goes with the plan, e.g. pick up at 15:00."},
      },
      required=("from_date", "action"), destructive=True, idempotent=True, parents_only=True)
def plan_days(context, args):
    action = {"normal": BulkPlanForm.RESET}.get(args["action"], args["action"])
    if action != BulkPlanForm.TIMES and ("planned_from" in args or "planned_until" in args):
        raise ToolError("planned_from and planned_until only go with action=times.")
    form = valid(BulkPlanForm({
        "start": args["from_date"], "end": args.get("until_date", args["from_date"]), "action": action,
        "planned_start": args.get("planned_from"), "planned_end": args.get("planned_until"),
        "include_weekends": args.get("include_non_working_days", False), "note": args.get("note", ""),
    }), {"start": "from_date", "end": "until_date", "planned_start": "planned_from/planned_until"})
    changed, emailed = services.plan_days(form, context.user, context.base_url)
    if not changed:
        raise ToolError("Nothing changed: none of these days is a working day under the contract. For other days set "
                        "include_non_working_days to true (a contract has to cover them).")
    result = {"changed_days": len(changed), "nanny_emailed": emailed, "time_account": current_balance()}
    infos = {d.date: d for d in engine.compute_days(changed[0], changed[-1])}
    result["days"] = [
        {**when(d), "status": infos[d].status,
         "planned": timespan(infos[d].planned) if infos[d].planned_minutes else None,
         "time_account_change": hm_signed(infos[d].delta if infos[d].counted else infos[d].projected_delta),
         "expected_only": not infos[d].counted}
        for d in changed
    ]
    if any(infos[d].status in (Status.HOLIDAY, Status.VACATION) for d in changed):
        result["note"] = "Some of these days are a public holiday or vacation and stay that; see their status."
    return result


# --- public holidays ----------------------------------------------------------------------------


def holiday_info(holiday):
    return {"holiday_id": holiday.pk, **when(holiday.date), "name": holiday.name}


@tool("get_holidays", "Get public holidays",
      "The public holidays entered for a year. Only days entered here are treated as holidays: nothing is owed and they "
      "don't use vacation days.",
      {"year": {"type": "integer", "description": "Default: this year."}},
      read_only=True, idempotent=True, parents_only=True)
def get_holidays(context, args):
    year = year_of(args)
    return {"year": year, "holidays": [holiday_info(h) for h in Holiday.objects.filter(date__year=year)]}


@tool("add_holiday", "Add a public holiday",
      "Enters a public holiday (one day). Emails the nanny if the day is today or later. For the family's own holidays "
      "use plan_days with not_needed instead.",
      {"date": date_arg("The day."), "name": {"type": "string", "maxLength": 100}},
      required=("date", "name"), parents_only=True)
def add_holiday(context, args):
    form = valid(HolidayForm(args))
    holiday, emailed = services.add_holiday(form, context.user, context.base_url)
    return {"added": holiday_info(holiday), "nanny_emailed": emailed}


@tool("remove_holiday", "Remove a public holiday",
      "Removes a public holiday (holiday_id from get_holidays); the day follows the normal schedule again. Emails the "
      "nanny if the day is today or later.",
      {"holiday_id": {"type": "integer"}}, required=("holiday_id",), destructive=True, parents_only=True)
def remove_holiday(context, args):
    holiday = find(Holiday, args["holiday_id"], "holiday", "get_holidays")
    info = holiday_info(holiday)
    return {"removed": info, "nanny_emailed": services.remove_holiday(holiday, context.user, context.base_url)}


# --- evenings and overnights --------------------------------------------------------------------

ENGAGEMENT = {
    "date": date_arg("The day it starts."),
    "kind": {"type": "string", "enum": Extra.Kind.values,
             "description": "overnight: the nanny sleeps there. A late evening past midnight is still an evening."},
    "start": time_arg("Start."),
    "end": time_arg("End; at or before the start means the next day."),
    "compensation": {"type": "string", "enum": Extra.Settlement.values,
                     "description": "paid: at the hourly rate with the month's salary. time_off: the hours are added to the "
                                    "time account instead. Needed for an evening: ask if it wasn't said. Overnights are always paid."},
    "note": NOTE,
}
ENGAGEMENT_FIELDS = {"date": "date", "kind": "kind", "start": "start", "end": "end", "compensation": "settlement", "note": "note"}


def saved_engagement(context, form):
    extra = services.save_extra(valid(form, {"settlement": "compensation"}), context.user)
    others = Extra.objects.filter(date=extra.date).exclude(pk=extra.pk)
    contract = engine.contract_lookup()(extra.date)
    result = {"engagement": engagement_info(context, extra, contract), "time_account": current_balance()}
    if others:
        result["also_on_this_day"] = [engagement_info(context, e, contract) for e in others]
    return result


@tool("add_engagement", "Add an evening or overnight",
      "Adds an evening (babysitting after or outside the regular hours) or an overnight stay, on top of the day's normal "
      "hours, planned or already done. An overnight is paid at the hourly rate outside the night hours, plus the night "
      "flat rate. Time off from an evening counts from the day of the evening on. Don't also enter these hours with edit_day.",
      ENGAGEMENT, required=("date", "kind", "start", "end"))
def add_engagement(context, args):
    if args["kind"] == Extra.Kind.EVENING and "compensation" not in args:
        raise ToolError("Is the evening paid or time_off (added to the time account)? Ask, then give compensation.")
    data = {ENGAGEMENT_FIELDS[name]: value for name, value in args.items()}
    data.setdefault("settlement", Extra.Settlement.PAID)
    return saved_engagement(context, ExtraForm(data))


@tool("change_engagement", "Change an evening or overnight",
      "Changes an evening or overnight (engagement_id from get_days). Only what you give changes.",
      {"engagement_id": {"type": "integer"}, **ENGAGEMENT}, required=("engagement_id",), destructive=True, idempotent=True)
def change_engagement(context, args):
    extra = find(Extra, args["engagement_id"], "engagement", "get_days")
    if extra.kind == Extra.Kind.OVERNIGHT and args.get("kind") == Extra.Kind.EVENING and "compensation" not in args:
        raise ToolError("Is the evening paid or time_off (added to the time account)? Ask, then give compensation.")
    return saved_engagement(context, ExtraForm(merged(extra, ExtraForm, args, ENGAGEMENT_FIELDS), instance=extra))


@tool("remove_engagement", "Remove an evening or overnight",
      "Deletes an evening or overnight (engagement_id from get_days).",
      {"engagement_id": {"type": "integer"}}, required=("engagement_id",), destructive=True)
def remove_engagement(context, args):
    extra = find(Extra, args["engagement_id"], "engagement", "get_days")
    info = engagement_info(context, extra, engine.contract_lookup()(extra.date))
    extra.delete()
    return {"removed": info, "time_account": current_balance()}


# --- trips --------------------------------------------------------------------------------------


@tool("get_trips", "Get trips",
      "A month's trips with the nanny's car and their total. `usual_trips` are earlier purposes with the km of the "
      "latest trip, the most frequent first.",
      {"month": MONTH}, read_only=True, idempotent=True)
def get_trips(context, args):
    first = args.get("month") or timezone.localdate()
    trips = list(Trip.objects.filter(date__year=first.year, date__month=first.month))
    result = {
        "month": f"{first:%Y-%m}",
        "trips": [trip_info(t) for t in trips],
        "total_km": float(sum(t.km for t in trips)),
        "usual_trips": [{"purpose": t["purpose"], "km": float(t["km"])} for t in services.usual_trips()],
    }
    if context.user.is_parent:
        result["total_eur"] = eur(engine.mileage_pay(trips))
    return result


TRIP = {
    "date": date_arg("The day of the trip."),
    "purpose": {"type": "string", "maxLength": 200, "description": "E.g. swimming."},
    "km": {"type": "number", "minimum": 0, "description": "Total distance driven, at most one decimal."},
}


def saved_trip(context, form):
    trip = services.save_trip(valid(form), context.user)
    others = Trip.objects.filter(date=trip.date).exclude(pk=trip.pk)
    return {"trip": trip_info(trip)} | ({"also_on_this_day": [trip_info(t) for t in others]} if others else {})


@tool("add_trip", "Add a trip",
      "Adds a drive with the nanny's own car that the parents asked for. Not the way to and from work. If km is left out, "
      "the km of the latest trip with the same purpose are used, as the app suggests them; never guess km.",
      TRIP, required=("date", "purpose"))
def add_trip(context, args):
    if "km" not in args:
        purpose = args["purpose"].lower()
        earlier = next((t for t in services.usual_trips(limit=None) if t["purpose"].lower() == purpose), None)
        if earlier is None:
            raise ToolError(f"km is needed: there's no earlier trip “{args['purpose']}” to take it from. Ask how far it was.")
        args["km"] = earlier["km"]
    return saved_trip(context, TripForm(args))


@tool("change_trip", "Change a trip",
      "Changes a trip (trip_id from get_trips or get_days). Only what you give changes.",
      {"trip_id": {"type": "integer"}, **TRIP}, required=("trip_id",), destructive=True, idempotent=True)
def change_trip(context, args):
    trip = find(Trip, args["trip_id"], "trip", "get_trips")
    return saved_trip(context, TripForm(merged(trip, TripForm, args, {n: n for n in TRIP}), instance=trip))


@tool("remove_trip", "Remove a trip", "Deletes a trip (trip_id from get_trips or get_days).",
      {"trip_id": {"type": "integer"}}, required=("trip_id",), destructive=True)
def remove_trip(context, args):
    trip = find(Trip, args["trip_id"], "trip", "get_trips")
    info = trip_info(trip)
    trip.delete()
    return {"removed": info}


# --- vacation -----------------------------------------------------------------------------------


def year_of(args):
    year = args.get("year", timezone.localdate().year)
    if not 2000 <= year <= 2100:
        raise ToolError("year must be a year like 2026.")
    return year


@tool("get_vacation", "Get vacation",
      "The nanny's vacation in a calendar year: allowance, booked, requested (not decided yet) and left (allowance minus "
      "booked), and every vacation with its vacation_id and status (requested, approved, declined). Only working days "
      "that aren't public holidays use vacation days.",
      {"year": {"type": "integer", "description": "Default: this year."}}, read_only=True, idempotent=True)
def get_vacation(context, args):
    year = year_of(args)
    vacations = Vacation.objects.filter(start_date__year__lte=year, end_date__year__gte=year)
    return {"vacation_days": vacation_totals(year), "vacations": [vacation_info(v) for v in vacations]}


@tool("add_vacation", "Add or request vacation",
      "The nanny's vacation, first to last day. From a parent it is approved at once; from the nanny it is a request "
      "that is emailed to the parents. Not for the family being away without the nanny taking vacation: that is "
      "plan_days with not_needed. There are no half days. To change a vacation, remove it and add it again.",
      {"from_date": date_arg("First day."), "until_date": date_arg("Last day, included."), "note": NOTE},
      required=("from_date", "until_date"))
def add_vacation(context, args):
    start, end = args["from_date"], args["until_date"]
    form = valid(VacationForm({"start_date": start, "end_date": end, "note": args.get("note", "")}),
                 {"start_date": "from_date", "end_date": "until_date"})
    overlapping = [vacation_info(v) for v in Vacation.objects.filter(start_date__lte=end, end_date__gte=start)
                   .exclude(status=Vacation.Status.REJECTED)]
    vac = services.add_vacation(form, context.user, context.base_url)
    result = {"vacation": vacation_info(vac), "vacation_days": vacation_totals(vac.start_date.year)}
    if overlapping:
        result["warning"] = "It overlaps vacation that was already there; remove one of them if this wasn't intended."
        result["overlaps"] = overlapping
    return result


@tool("decide_vacation", "Approve or decline vacation",
      "Approves or declines a vacation request (vacation_id from get_overview or get_vacation) and emails the nanny.",
      {"vacation_id": {"type": "integer"}, "decision": {"type": "string", "enum": ["approve", "decline"]}},
      required=("vacation_id", "decision"), destructive=True, parents_only=True)
def decide_vacation(context, args):
    vac = find(Vacation, args["vacation_id"], "vacation", "get_vacation")
    if vac.status != Vacation.Status.PENDING:
        raise ToolError(f"This vacation is already {vacation_info(vac)['status']}. Remove it if it shouldn't stay.")
    services.decide_vacation(vac, context.user, approve=args["decision"] == "approve")
    return {"vacation": vacation_info(vac), "vacation_days": vacation_totals(vac.start_date.year)}


@tool("remove_vacation", "Remove vacation",
      "Deletes a vacation or request (vacation_id from get_vacation); the days are normal working days again. The nanny "
      "can only withdraw their own undecided request; parents can remove any. Nobody is emailed.",
      {"vacation_id": {"type": "integer"}}, required=("vacation_id",), destructive=True)
def remove_vacation(context, args):
    vac = find(Vacation, args["vacation_id"], "vacation", "get_vacation")
    info = vacation_info(vac)
    try:
        services.remove_vacation(vac, context.user)
    except PermissionDenied:
        raise ToolError("Only a parent can remove this vacation: it's already decided or someone else entered it.")
    return {"removed": info, "vacation_days": vacation_totals(vac.start_date.year)}


# --- time account -------------------------------------------------------------------------------


def adjustment_info(adjustment):
    return {
        "adjustment_id": adjustment.pk,
        "date": adjustment.date.isoformat(),
        "kind": AdjustmentForm.PAYOUT if adjustment.paid_out else AdjustmentForm.CORRECTION,
        "time_account_change": hm_signed(adjustment.minutes),
        "note": adjustment.note or None,
    }


@tool("adjust_time_account", "Pay out hours or correct the time account",
      "Changes the time account directly. `payout` takes extra hours off it and pays them at the hourly rate with that "
      "month's salary; hours is positive. `correction` only changes the balance, without pay: positive hours add, "
      "negative remove. Not for hours worked or taken off on a day: use edit_day or plan_days. It affects pay, so "
      "only use it when a parent clearly asks for it.",
      {
          "kind": {"type": "string", "enum": [AdjustmentForm.PAYOUT, AdjustmentForm.CORRECTION]},
          "hours": {"type": "number", "description": "Decimal hours: 1.5 is 1h30m."},
          "date": date_arg("The day it counts from; its month pays a payout. Default: today."),
          "note": NOTE,
      },
      required=("kind", "hours"), destructive=True, parents_only=True)
def adjust_time_account(context, args):
    form = valid(AdjustmentForm({"date": timezone.localdate(), "note": "", **args}))
    before = current_balance()
    adjustment = services.add_adjustment(form, context.user)
    result = {"adjustment": adjustment_info(adjustment), "time_account_before": before, "time_account": current_balance()}
    if adjustment.date > timezone.localdate():
        result["note"] = "It's dated in the future, so today's time account doesn't include it yet."
    if adjustment.paid_out:
        contract = engine.contract_lookup()(adjustment.date)
        result["pay_eur"] = eur(engine.minutes_to_money(-adjustment.minutes, contract.hourly_rate)) if contract else 0
        result["paid_with_month"] = f"{adjustment.date:%Y-%m}"
    return result


@tool("remove_adjustment", "Remove an adjustment",
      "Deletes a payout or correction of the time account (adjustment_id from get_month).",
      {"adjustment_id": {"type": "integer"}}, required=("adjustment_id",), destructive=True, parents_only=True)
def remove_adjustment(context, args):
    adjustment = find(Adjustment, args["adjustment_id"], "adjustment", "get_month")
    info = adjustment_info(adjustment)
    adjustment.delete()
    return {"removed": info, "time_account": current_balance()}
