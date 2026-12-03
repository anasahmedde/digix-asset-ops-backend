"""How long somebody was actually at a site.

A check-in starts the clock and a check-out stops it. People forget the
second one, and a check-in left open would otherwise run on for days. So
time is counted day by day: a day without a check-out ends at the last
thing the person was seen doing that day (a job step, a photo, a cost, a
check-in elsewhere), and a later day without a check-in starts at the
first. Those ends are marked as reckoned, so whoever reads the hours knows
which were recorded and which were worked out.
"""
from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta

from django.utils import timezone

from common.read_once import read_once, reading

from .models import AttendanceRecord


def _day_bounds(t):
    day = timezone.localtime(t).date()
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1) - timedelta(microseconds=1)


# ponytail: a page being read loads a person's whole record once and cuts every
# day out of it; add a floor date if somebody's history reaches tens of thousands.
@read_once(lambda user_id: user_id)
def every_record(user_id):
    """Everything this person checked in or out of, oldest first."""
    return list(AttendanceRecord.objects.filter(user_id=user_id).order_by("created_at"))


@read_once(lambda user_id: user_id)
def _every_moment(user_id):
    return _moments(user_id)


def _moments(user_id, **window):
    from apps.maintenance.models import MaintenanceActivity
    from apps.sites.models import InstallationActivity

    out = list(
        AttendanceRecord.objects.filter(user_id=user_id, **{f"created_at__{k}": v for k, v in window.items()})
        .values_list("created_at", flat=True)
    )
    for model in (MaintenanceActivity, InstallationActivity):
        out += model.objects.filter(
            actor_id=user_id, **{f"at__{k}": v for k, v in window.items()}
        ).values_list("at", flat=True)
    return sorted(out)


def _seen(user_id, since, until):
    """Every moment this person was recorded doing something, in a window."""
    if reading():
        every = _every_moment(user_id)
        return every[bisect_left(every, since):bisect_right(every, until)]
    return _moments(user_id, gte=since, lte=until)


def last_seen(user_id, since, until):
    """The last moment this person was seen working, or `since` if never."""
    seen = _seen(user_id, since, until)
    return seen[-1] if seen else since


def forgotten_close(user_id, opened):
    """When something opened on a past day and never closed is taken to have ended.

    At least a second after it opened, so the close is always the latest record.
    """
    return max(last_seen(user_id, opened, _day_bounds(opened)[1]), opened + timedelta(seconds=1))


def spells(user_id, site_id, start, end):
    """Each day's time this person was checked in at this site, touching [start, end].

    A list of {"from", "to", "reckoned"}; "reckoned" is True where an end
    came from the day's work rather than a check-in or check-out.
    """
    since, until = start - timedelta(days=3), end + timedelta(days=1)
    if reading():
        recs = [
            (r.check_type, r.site_id, r.created_at) for r in every_record(user_id) if since <= r.created_at <= until
        ]
    else:
        recs = list(
            AttendanceRecord.objects.filter(user_id=user_id, created_at__gte=since, created_at__lte=until)
            .order_by("created_at").values_list("check_type", "site_id", "created_at")
        )
    out = []
    for i, (kind, where, cin) in enumerate(recs):
        if kind != AttendanceRecord.CheckType.CHECK_IN or where != site_id:
            continue
        # The next record of any kind ends it: a check-out, or a check-in
        # somewhere else, which means they had left.
        cout = recs[i + 1][2] if i + 1 < len(recs) else None
        out += split_days(user_id, cin, cout, start, end)
    return out


def split_days(user_id, cin, cout, start, end):
    """One stretch from `cin` to `cout` (None: still going), cut day by day.

    A day it runs past ends at the last work recorded that day; a later day
    starts at the first. Only the days touching [start, end] are kept.
    """
    now = timezone.now()
    out = []
    day_from, last_day = cin, cout or min(now, end)
    while day_from <= last_day:
        day_start, day_end = _day_bounds(day_from)
        if day_from != cin:
            # A later day with no check-in: from the first thing they did.
            seen = _seen(user_id, day_start, min(day_end, last_day))
            if not seen:
                day_from = day_end + timedelta(microseconds=1)
                continue
            day_from = seen[0]
        if cout is not None and cout <= day_end:
            to, reckoned = cout, day_from != cin
        elif cout is None and day_end >= now:
            to, reckoned = now, day_from != cin  # still there
        else:
            to, reckoned = last_seen(user_id, day_from, day_end), True
        if to >= start and day_from <= end and to > day_from:
            out.append({"from": day_from, "to": to, "reckoned": reckoned})
        day_from = day_end + timedelta(microseconds=1)
    return out


def hours(found) -> float:
    return round(sum((s["to"] - s["from"]).total_seconds() for s in found) / 3600, 2)
