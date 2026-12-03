import io
from datetime import timedelta

import pytest
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.suppliers.models import Supplier
from apps.tickets.models import Ticket, TicketIssueType, add_business_days
from apps.tickets.tasks import escalate_overdue_tickets


def _about(device=True, asset="TKT-ABOUT-1"):
    """What a ticket is about, for tests that are about something else.

    The API requires an asset, a category and a priority on every new
    ticket; a payload can still override any of them after this spread.
    A test that names its assets in `devices` passes device=False.
    """
    from apps.assets.models import Device

    from apps.tickets.models import TicketIssueType

    kind, _ = TicketIssueType.objects.get_or_create(name="General Fault")
    basics = {"category": "repair", "priority": "medium", "issue_type": str(kind.id)}
    if not device:
        return basics
    dev, _ = Device.objects.get_or_create(
        asset_code=asset,
        defaults={"serial_number": f"SN-{asset}", "status": Device.Status.ACTIVE},
    )
    return {"device": str(dev.id), **basics}


def _own_steps(reporter, **kw):
    """The id of a ticket that carries its own steps.

    A ticket raised on an asset opens a maintenance job, and assigning,
    starting, reviewing and closing happen there (apps/maintenance/
    test_corrective.py). The ticket's own steps are for one with no job:
    those raised before the register took the work over.
    """
    return str(Ticket.objects.create(**{"title": "Older ticket", "reported_by": reporter, **kw}).pk)


def _client(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")
    buf.seek(0)
    buf.name = "proof.png"
    return buf


@pytest.fixture
def people(db):
    return {
        "ops": User.objects.create_user(username="wf-ops", password="x", role="ops_manager"),
        "marketing": User.objects.create_user(username="wf-mkt", password="x", role="marketing"),
        "tech": User.objects.create_user(username="wf-tech", password="x", role="technician"),
    }


@pytest.mark.django_db
def test_issue_types_seeded():
    assert TicketIssueType.objects.count() >= 19
    assert TicketIssueType.objects.filter(name="Module Burnt").exists()


@pytest.mark.django_db
def test_occurrence_and_sla(people):
    """The same asset can fail again once the first fault is closed, and the
    second report counts as its second; while the first is open it is refused."""
    from apps.assets.models import Brand, Device, DeviceModel

    model = DeviceModel.objects.create(brand=Brand.objects.create(name="WFB"), name="WF-55")
    device = Device.objects.create(device_model=model, serial_number="WF-SN-1", status=Device.Status.ACTIVE)

    c = _client(people["marketing"])
    body = {**_about(), "title": "dark", "priority": "critical", "device": str(device.id)}
    first = c.post("/api/tickets/", body, format="json")
    assert first.status_code == 201, first.content
    again = c.post("/api/tickets/", body, format="json")
    assert again.status_code == 400 and first.json()["ticket_number"] in str(again.json()["device"])

    t = Ticket.objects.get(pk=first.json()["id"])
    t.status = Ticket.Status.CLOSED
    t.save()
    second = c.post("/api/tickets/", body, format="json")
    assert second.status_code == 201, second.content
    assert first.json()["occurrence"] == 1 and second.json()["occurrence"] == 2
    # critical SLA = 4h
    assert t.response_due_at and abs((t.response_due_at - t.created_at) - timedelta(hours=4)) < timedelta(minutes=1)


@pytest.mark.django_db
def test_assignment_is_operations_only(people):
    c_mkt = _client(people["marketing"])
    r = c_mkt.post("/api/tickets/", {**_about(), "title": "no self-assign", "assigned_to": str(people["tech"].id)}, format="json")
    assert r.status_code == 400  # marketing cannot assign at creation

    tid = _own_steps(people["marketing"])
    r = c_mkt.post(f"/api/tickets/{tid}/assign/", {"assigned_to": str(people["tech"].id)}, format="json")
    assert r.status_code == 403

    c_ops = _client(people["ops"])
    vendor = Supplier.objects.create(name="WF Vendor")
    r = c_ops.post(f"/api/tickets/{tid}/assign/", {"assigned_to": str(people["tech"].id), "assigned_vendor": str(vendor.id)}, format="json")
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["assigned_to"] == str(people["tech"].id)
    assert body["assigned_vendor"] == str(vendor.id)


@pytest.mark.django_db
def test_a_new_ticket_reaches_whoever_hands_tickets_out(people):
    """On an asset with its own technician the job goes straight to them -
    and whoever assigns tickets still hears that a ticket was raised. On an
    asset with nobody of its own, it waits on them to assign it."""
    from apps.assets.models import Device
    from apps.notifications.models import Notification

    ops, mkt, tech = people["ops"], people["marketing"], people["tech"]
    own = Device.objects.create(
        asset_code="TKT-OWN-1", serial_number="TKT-OWN-SN-1", status=Device.Status.ACTIVE, assigned_technician=tech,
    )
    r = _client(mkt).post("/api/tickets/", {**_about(), "title": "screen dark", "device": str(own.id)}, format="json")
    assert r.status_code == 201, r.content
    body = r.json()
    assert Notification.objects.filter(recipient=tech, notification_type="maintenance_reminder").exists()
    told = Notification.objects.get(recipient=ops, ticket_id=body["id"])
    assert body["ticket_number"] in told.title and "wf-tech" in told.title
    assert told.link == f"/tickets?open={body['id']}" and not told.is_actionable
    # The one who raised it is not told about their own ticket.
    assert not Notification.objects.filter(recipient=mkt, ticket_id=body["id"]).exists()

    r = _client(mkt).post("/api/tickets/", {**_about(), "title": "nobody's asset"}, format="json")
    assert r.status_code == 201, r.content
    waiting = Notification.objects.get(recipient=ops, ticket_id=r.json()["id"])
    assert waiting.is_actionable and "awaiting assignment" in waiting.title


@pytest.mark.django_db
def test_status_not_writable_via_patch(people):
    c = _client(people["ops"])
    tid = c.post("/api/tickets/", {**_about(), "title": "patch-guard"}, format="json").json()["id"]
    r = c.patch(f"/api/tickets/{tid}/", {"status": "closed"}, format="json")
    assert r.status_code == 200
    assert Ticket.objects.get(pk=tid).status == "open"  # silently ignored (read-only)


@pytest.mark.django_db
def test_full_meeting_workflow(people):
    ops, mkt, tech = people["ops"], people["marketing"], people["tech"]
    c_ops, c_mkt, c_tech = _client(ops), _client(mkt), _client(tech)

    # Marketing raised it; Operations assigns.
    tid = _own_steps(mkt, title="screen down", priority="high")
    assert c_ops.post(f"/api/tickets/{tid}/assign/", {"assigned_to": str(tech.id)}, format="json").status_code == 200

    # Technician visits and starts work.
    assert c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json").status_code == 200

    # Finds a bigger issue → seeks ops approval (notes required).
    r = c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "pending_ops_approval"}, format="json")
    assert r.status_code == 400  # notes required
    r = c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "pending_ops_approval", "notes": "Module burnt, needs replacement"}, format="json")
    assert r.status_code == 200

    # Technician cannot self-approve; Ops routes to client approval.
    assert c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json").status_code == 403
    assert c_ops.post(f"/api/tickets/{tid}/transition/", {"status": "pending_client_approval"}, format="json").status_code == 200

    # Technician cannot relay the client decision; Marketing approves the expense.
    assert c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json").status_code == 403
    assert c_mkt.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json").status_code == 200

    # Rectified: completion with parts + proof photo (multipart).
    r = c_tech.post(
        f"/api/tickets/{tid}/submit-completion/",
        {"completion_notes": "Replaced module", "parts_used": "1x P6 module, 2x ribbon cables", "images": [_png()]},
        format="multipart",
    )
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["parts_used"].startswith("1x P6")
    assert any(a["attachment_type"] == "completion" for a in body["attachments"])

    # Ops reviews the rectification; Marketing closes after client sign-off.
    assert c_ops.post(f"/api/tickets/{tid}/review/", {"action": "approve"}, format="json").status_code == 200
    assert c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "closed"}, format="json").status_code == 403
    assert c_mkt.post(f"/api/tickets/{tid}/transition/", {"status": "closed"}, format="json").status_code == 200
    assert Ticket.objects.get(pk=tid).status == "closed"


@pytest.mark.django_db
def test_client_decline_goes_on_hold_then_closable(people):
    ops, mkt, tech = people["ops"], people["marketing"], people["tech"]
    c_ops, c_mkt, c_tech = _client(ops), _client(mkt), _client(tech)

    tid = _own_steps(mkt)
    c_ops.post(f"/api/tickets/{tid}/assign/", {"assigned_to": str(tech.id)}, format="json")
    c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json")
    c_tech.post(f"/api/tickets/{tid}/transition/", {"status": "pending_ops_approval", "notes": "needs parts"}, format="json")
    c_ops.post(f"/api/tickets/{tid}/transition/", {"status": "pending_client_approval"}, format="json")
    r = c_mkt.post(f"/api/tickets/{tid}/transition/", {"status": "on_hold", "notes": "Client declined the expense"}, format="json")
    assert r.status_code == 200, r.content
    r = c_mkt.post(f"/api/tickets/{tid}/transition/", {"status": "closed"}, format="json")
    assert r.status_code == 200
    assert Ticket.objects.get(pk=tid).status == "closed"


@pytest.mark.django_db
def test_escalation_task(people):
    c = _client(people["marketing"])
    tid = c.post("/api/tickets/", {**_about(), "title": "stale ticket", "priority": "critical"}, format="json").json()["id"]
    Ticket.objects.filter(pk=tid).update(response_due_at=timezone.now() - timedelta(hours=1))

    assert escalate_overdue_tickets() == 1
    t = Ticket.objects.get(pk=tid)
    assert t.escalated and t.escalated_at
    from apps.notifications.models import Notification

    assert Notification.objects.filter(ticket=t, notification_type="ticket_escalated", recipient=people["ops"]).exists()
    # Second run is a no-op (escalate once).
    assert escalate_overdue_tickets() == 0


@pytest.mark.django_db
def test_comment_with_image(people):
    c = _client(people["marketing"])
    tid = c.post("/api/tickets/", {**_about(), "title": "img comment"}, format="json").json()["id"]
    r = c.post(f"/api/tickets/{tid}/comments/", {"content": "see photo", "image": _png()}, format="multipart")
    assert r.status_code == 201, r.content
    assert r.json()["image"], "image URL missing"
    # text-only and image-only still work; empty rejected
    assert c.post(f"/api/tickets/{tid}/comments/", {"content": "plain"}, format="json").status_code == 201
    r = c.post(f"/api/tickets/{tid}/comments/", {"image": _png()}, format="multipart")
    assert r.status_code == 201
    assert c.post(f"/api/tickets/{tid}/comments/", {"content": ""}, format="json").status_code == 400


@pytest.mark.django_db
def test_technician_sees_only_own_tickets(people):
    ops, mkt, tech = people["ops"], people["marketing"], people["tech"]
    other = User.objects.create_user(username="wf-tech2", password="x", role="technician")

    mine, theirs = _own_steps(mkt, title="for tech"), _own_steps(mkt, title="for other")
    c_ops, c_mkt = _client(ops), _client(mkt)
    c_ops.post(f"/api/tickets/{mine}/assign/", {"assigned_to": str(tech.id)}, format="json")
    c_ops.post(f"/api/tickets/{theirs}/assign/", {"assigned_to": str(other.id)}, format="json")

    c_tech = _client(tech)
    ids = [t["id"] for t in c_tech.get("/api/tickets/").json()["results"]]
    assert mine in ids and theirs not in ids
    # detail access to someone else's ticket is denied too
    assert c_tech.get(f"/api/tickets/{theirs}/").status_code == 404
    # tickets a technician raises themselves stay visible
    raised = c_tech.post("/api/tickets/", {**_about(), "title": "raised by tech"}, format="json").json()["id"]
    ids = [t["id"] for t in c_tech.get("/api/tickets/").json()["results"]]
    assert raised in ids

    # oversight + marketing see everything
    for c in (c_ops, c_mkt):
        ids = [t["id"] for t in c.get("/api/tickets/").json()["results"]]
        assert mine in ids and theirs in ids


# ── Escalation engine (policy-driven, three triggers) ─────────────────

@pytest.fixture
def heads(db):
    return {
        "group_head": User.objects.create_user(username="esc-gh", password="x", role="group_head"),
        "ops": User.objects.create_user(username="esc-ops", password="x", role="ops_manager"),
        "mkt": User.objects.create_user(username="esc-mkt", password="x", role="marketing"),
    }


def _mk_ticket(reporter, **kw):
    defaults = dict(title="Esc test", description="d", priority="medium", reported_by=reporter)
    defaults.update(kw)
    return Ticket.objects.create(**defaults)


@pytest.mark.django_db
def test_response_sla_escalates_to_group_head(heads):
    from apps.notifications.models import Notification

    t = _mk_ticket(heads["mkt"])
    Ticket.objects.filter(pk=t.pk).update(response_due_at=timezone.now() - timedelta(hours=1))

    assert escalate_overdue_tickets() >= 1
    t.refresh_from_db()
    assert t.escalated is True
    assert Notification.objects.filter(recipient=heads["group_head"], ticket=t, notification_type="ticket_escalated").exists()
    assert Notification.objects.filter(recipient=heads["ops"], ticket=t).exists()

    # one-shot: a second run must not re-escalate
    assert escalate_overdue_tickets() == 0


@pytest.mark.django_db
def test_assignment_sla_escalates_after_24h(heads):
    from apps.notifications.models import Notification

    t = _mk_ticket(heads["mkt"])
    # park it unassigned for 25h; keep response SLA satisfied so only the
    # assignment trigger fires
    Ticket.objects.filter(pk=t.pk).update(
        created_at=timezone.now() - timedelta(hours=25),
        response_due_at=timezone.now() + timedelta(hours=24),
    )

    assert escalate_overdue_tickets() == 1
    t.refresh_from_db()
    assert t.assignment_escalated is True
    assert t.escalated is False
    assert Notification.objects.filter(recipient=heads["group_head"], ticket=t).exists()


@pytest.mark.django_db
def test_assigned_ticket_not_assignment_escalated(heads, people):
    t = _mk_ticket(heads["mkt"], assigned_to=people["tech"])
    Ticket.objects.filter(pk=t.pk).update(
        created_at=timezone.now() - timedelta(hours=48),
        response_due_at=timezone.now() + timedelta(hours=24),
    )
    escalate_overdue_tickets()
    t.refresh_from_db()
    assert t.assignment_escalated is False


@pytest.mark.django_db
def test_due_date_escalates_active_only(heads):
    t_active = _mk_ticket(heads["mkt"], due_date=timezone.now().date() - timedelta(days=1))
    t_closed = _mk_ticket(heads["mkt"], due_date=timezone.now().date() - timedelta(days=1))
    Ticket.objects.filter(pk__in=[t_active.pk, t_closed.pk]).update(
        created_at=timezone.now(), response_due_at=timezone.now() + timedelta(hours=24)
    )
    Ticket.objects.filter(pk=t_closed.pk).update(status="closed")

    escalate_overdue_tickets()
    t_active.refresh_from_db(); t_closed.refresh_from_db()
    assert t_active.due_date_escalated is True
    assert t_closed.due_date_escalated is False


# ── Wave 4: multi-stage escalation (ES-03/04) ──────────────────────────

@pytest.mark.django_db
def test_stage2_fires_only_after_own_offset(heads):
    from apps.notifications.models import Notification

    t = _mk_ticket(heads["mkt"])
    Ticket.objects.filter(pk=t.pk).update(response_due_at=timezone.now() - timedelta(hours=1))

    assert escalate_overdue_tickets() == 1  # stage 1 only
    t.refresh_from_db()
    assert t.escalated is True and t.escalated_at  # legacy booleans still sync
    assert "response_sla:1" in t.escalation_state
    assert "response_sla:2" not in t.escalation_state

    # stage-2 threshold (anchor + 24h) not reached yet -> nothing new fires
    assert escalate_overdue_tickets() == 0

    Ticket.objects.filter(pk=t.pk).update(response_due_at=timezone.now() - timedelta(hours=25))
    assert escalate_overdue_tickets() == 1  # stage 2
    t.refresh_from_db()
    assert "response_sla:2" in t.escalation_state
    assert Notification.objects.filter(
        ticket_id=t.pk, notification_type="ticket_escalated", title__contains="(stage 2)"
    ).exists()


@pytest.mark.django_db
def test_stage_recipients_follow_each_stage_policy(heads):
    from apps.notifications.models import Notification
    from apps.setup.models import EscalationPolicy

    EscalationPolicy.objects.filter(scope="ticket", trigger="response_sla", stage=2).update(
        escalate_to_role="ops_manager", also_notify_role=""
    )
    t = _mk_ticket(heads["mkt"])
    Ticket.objects.filter(pk=t.pk).update(response_due_at=timezone.now() - timedelta(hours=30))

    # Both stage thresholds already elapsed -> both fire on one run.
    assert escalate_overdue_tickets() == 2

    stage2 = Notification.objects.filter(ticket_id=t.pk, title__contains="(stage 2)")
    stage2_recipients = {n.recipient_id for n in stage2}
    assert heads["ops"].id in stage2_recipients
    assert heads["group_head"].id not in stage2_recipients
    # stage 1 still followed its own policy (group head + ops)
    stage1 = Notification.objects.filter(ticket_id=t.pk).exclude(title__contains="(stage 2)")
    assert heads["group_head"].id in {n.recipient_id for n in stage1}


@pytest.mark.django_db
def test_escalation_state_recorded_once_and_rerun_noop(heads):
    t = _mk_ticket(heads["mkt"])
    Ticket.objects.filter(pk=t.pk).update(response_due_at=timezone.now() - timedelta(hours=48))

    assert escalate_overdue_tickets() == 2
    t.refresh_from_db()
    first_state = dict(t.escalation_state)
    assert set(first_state) == {"response_sla:1", "response_sla:2"}

    assert escalate_overdue_tickets() == 0
    t.refresh_from_db()
    assert t.escalation_state == first_state  # keys and timestamps untouched


@pytest.mark.django_db
def test_legacy_escalated_ticket_not_refired(heads):
    """Rows escalated before the escalation_state ledger existed carry only
    the legacy boolean — stage 1 must not fire again for them."""
    t = _mk_ticket(heads["mkt"])
    Ticket.objects.filter(pk=t.pk).update(
        response_due_at=timezone.now() - timedelta(hours=1), escalated=True
    )
    assert escalate_overdue_tickets() == 0
    t.refresh_from_db()
    assert t.escalation_state == {}


@pytest.mark.django_db
def test_due_date_multi_stage(heads):
    # localdate: due dates are local calendar days, and the escalation ladder
    # anchors on local midnight.
    t_old = _mk_ticket(heads["mkt"], due_date=timezone.localdate() - timedelta(days=3))
    t_new = _mk_ticket(heads["mkt"], due_date=timezone.localdate() - timedelta(days=1))
    Ticket.objects.filter(pk__in=[t_old.pk, t_new.pk]).update(
        response_due_at=timezone.now() + timedelta(hours=24)
    )

    escalate_overdue_tickets()
    t_old.refresh_from_db(); t_new.refresh_from_db()
    # 3 days past due: stage 1 (day after) and stage 2 (24h later) both fired.
    assert set(t_old.escalation_state) == {"due_date:1", "due_date:2"}
    # 1 day past due: only stage 1 so far.
    assert set(t_new.escalation_state) == {"due_date:1"}
    assert t_old.due_date_escalated is True and t_new.due_date_escalated is True


@pytest.mark.django_db
def test_escalation_state_read_only_on_api(people):
    c = _client(people["marketing"])
    r = c.post(
        "/api/tickets/",
        {**_about(), "title": "state ro", "escalation_state": {"response_sla:1": "boom"}},
        format="json",
    )
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["escalation_state"] == {}
    tid = body["id"]

    r = c.patch(f"/api/tickets/{tid}/", {"escalation_state": {"x": "y"}}, format="json")
    assert r.status_code == 200
    assert Ticket.objects.get(pk=tid).escalation_state == {}

    # exposed on the list serializer too
    listing = c.get("/api/tickets/").json()["results"]
    assert listing and all("escalation_state" in row for row in listing)


@pytest.mark.django_db
def test_assign_action_stamps_assigned_at(heads, people):
    t = _mk_ticket(heads["mkt"])
    c = _client(heads["ops"])
    r = c.post(f"/api/tickets/{t.pk}/assign/", {"assigned_to": str(people["tech"].pk)}, format="json")
    assert r.status_code == 200
    t.refresh_from_db()
    assert t.assigned_to == people["tech"]
    assert t.assigned_at is not None


@pytest.mark.django_db
def test_group_head_can_assign(heads, people):
    t = _mk_ticket(heads["mkt"])
    c = _client(heads["group_head"])
    r = c.post(f"/api/tickets/{t.pk}/assign/", {"assigned_to": str(people["tech"].pk)}, format="json")
    assert r.status_code == 200


# ── TK-01 refinements: resolution SLA due dates + reopen window ────────

@pytest.mark.django_db
def test_due_date_auto_set_per_priority(people):
    c = _client(people["marketing"])
    now = timezone.now()
    expectations = {
        "critical": (now + timedelta(hours=24)).date(),
        "high": (now + timedelta(hours=48)).date(),
        "medium": add_business_days(now.date(), 5),
        "low": add_business_days(now.date(), 10),
    }
    for priority, expected in expectations.items():
        r = c.post("/api/tickets/", {**_about(asset=f"TKT-{priority}"), "title": f"sla {priority}", "priority": priority}, format="json")
        assert r.status_code == 201, r.content
        t = Ticket.objects.get(pk=r.json()["id"])
        assert t.due_date == expected, priority


@pytest.mark.django_db
def test_explicit_due_date_not_overridden(people):
    c = _client(people["marketing"])
    explicit = (timezone.now() + timedelta(days=30)).date()
    r = c.post(
        "/api/tickets/",
        {**_about(), "title": "explicit due", "priority": "critical", "due_date": explicit.isoformat()},
        format="json",
    )
    assert r.status_code == 201, r.content
    assert Ticket.objects.get(pk=r.json()["id"]).due_date == explicit


def test_add_business_days_skips_weekends():
    from datetime import date

    # Friday + 1 business day → Monday; Monday + 5 → next Monday.
    assert add_business_days(date(2026, 8, 28), 1) == date(2026, 8, 31)
    assert add_business_days(date(2026, 8, 31), 5) == date(2026, 9, 7)


def _closed_ticket(people):
    """Marketing raised it, Operations closes — returns the ticket id."""
    c_ops = _client(people["ops"])
    tid = _own_steps(people["marketing"])
    r = c_ops.post(f"/api/tickets/{tid}/transition/", {"status": "closed"}, format="json")
    assert r.status_code == 200, r.content
    return tid


@pytest.mark.django_db
def test_closed_at_stamped_on_close(people):
    tid = _closed_ticket(people)
    t = Ticket.objects.get(pk=tid)
    assert t.status == "closed"
    assert t.closed_at is not None
    assert abs(timezone.now() - t.closed_at) < timedelta(minutes=1)


@pytest.mark.django_db
def test_reopen_within_window_by_ops(people):
    tid = _closed_ticket(people)
    c_ops = _client(people["ops"])

    # Reopen reason is required.
    r = c_ops.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json")
    assert r.status_code == 400

    r = c_ops.post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "Fault recurred on site"},
        format="json",
    )
    assert r.status_code == 200, r.content
    t = Ticket.objects.get(pk=tid)
    assert t.status == "in_progress"
    assert t.closed_at is None  # cleared on reopen
    comment = t.comments.filter(comment_type="status_change").last()
    assert "reopen" in comment.content.lower()
    assert comment.old_status == "closed" and comment.new_status == "in_progress"


@pytest.mark.django_db
def test_reopen_by_reporter_within_window(people):
    tid = _closed_ticket(people)  # reported by marketing
    c_mkt = _client(people["marketing"])
    r = c_mkt.post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "Client says issue is back"},
        format="json",
    )
    assert r.status_code == 200, r.content
    assert Ticket.objects.get(pk=tid).status == "in_progress"


@pytest.mark.django_db
def test_reopen_after_window_rejected(people):
    tid = _closed_ticket(people)
    Ticket.objects.filter(pk=tid).update(closed_at=timezone.now() - timedelta(days=8))
    r = _client(people["ops"]).post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "too late"},
        format="json",
    )
    assert r.status_code == 400
    assert Ticket.objects.get(pk=tid).status == "closed"


@pytest.mark.django_db
def test_reopen_window_applies_to_legacy_closed_tickets(people):
    """Rows closed before closed_at existed must not fail open — the window
    falls back to updated_at."""
    tid = _closed_ticket(people)
    Ticket.objects.filter(pk=tid).update(
        closed_at=None, updated_at=timezone.now() - timedelta(days=30)
    )
    r = _client(people["ops"]).post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "way too late"},
        format="json",
    )
    assert r.status_code == 400
    assert Ticket.objects.get(pk=tid).status == "closed"


@pytest.mark.django_db
def test_legacy_closed_ticket_reopens_within_updated_at_window(people):
    tid = _closed_ticket(people)
    Ticket.objects.filter(pk=tid).update(
        closed_at=None, updated_at=timezone.now() - timedelta(days=2)
    )
    r = _client(people["ops"]).post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "fault recurred, legacy row"},
        format="json",
    )
    assert r.status_code == 200, r.content
    assert Ticket.objects.get(pk=tid).status == "in_progress"


@pytest.mark.django_db
def test_migration_backfills_closed_at_from_updated_at(people):
    import importlib

    from django.apps import apps as global_apps
    from django.db import connection

    migration = importlib.import_module("apps.tickets.migrations.0012_backfill_closed_at")
    backfill_closed_at = migration.backfill_closed_at

    tid_closed = _closed_ticket(people)
    stamp = timezone.now() - timedelta(days=10)
    Ticket.objects.filter(pk=tid_closed).update(closed_at=None, updated_at=stamp)
    t_open = _mk_ticket(people["marketing"])

    # A real schema_editor can't open inside the test transaction on SQLite;
    # the backfill only reads schema_editor.connection.alias.
    schema_editor_stub = type("SchemaEditorStub", (), {"connection": connection})
    backfill_closed_at(global_apps, schema_editor_stub)

    assert Ticket.objects.get(pk=tid_closed).closed_at == stamp
    assert Ticket.objects.get(pk=t_open.pk).closed_at is None


@pytest.mark.django_db
def test_reopen_denied_for_technician(people):
    c_ops = _client(people["ops"])
    tid = _own_steps(people["marketing"])
    # Assign the technician so the ticket stays visible to them, then close.
    c_ops.post(f"/api/tickets/{tid}/assign/", {"assigned_to": str(people["tech"].id)}, format="json")
    assert c_ops.post(f"/api/tickets/{tid}/transition/", {"status": "closed"}, format="json").status_code == 200

    # Even the assigned technician cannot reopen — only Operations or the reporter.
    r = _client(people["tech"]).post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "let me back in"},
        format="json",
    )
    assert r.status_code == 403
    assert Ticket.objects.get(pk=tid).status == "closed"

    # A completely unrelated technician cannot even see the ticket.
    other = User.objects.create_user(username="wf-tech-x", password="x", role="technician")
    r = _client(other).post(
        f"/api/tickets/{tid}/transition/",
        {"status": "in_progress", "notes": "n"},
        format="json",
    )
    assert r.status_code == 404


@pytest.fixture
def warranty_device(db):
    from apps.assets.models import Brand, Device, DeviceModel

    brand = Brand.objects.create(name="WtyBrand")
    dm = DeviceModel.objects.create(brand=brand, name="W-1")
    return Device.objects.create(device_model=dm, asset_code="AST-WTY-1", serial_number="WTY-1", status=Device.Status.ACTIVE)


def _make_warranty(device, wtype="client", months=12, start_offset_days=0):
    from datetime import timedelta as td

    from apps.warranties.models import Warranty

    start = timezone.localdate() - td(days=start_offset_days)
    return Warranty.objects.create(
        device=device, warranty_type=wtype, status="active",
        start_date=start, end_date=start + td(days=30 * months), months=months,
    )


def test_billability_defaults_under_client_warranty(people, warranty_device):
    warranty = _make_warranty(warranty_device)
    c = _client(people["marketing"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Panel flicker", "category": "repair",
        "device": str(warranty_device.pk), "priority": "high",
    }, format="json")
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["is_billable"] is False
    assert body["charge_to"] == "company"
    assert body["warranty"] == str(warranty.pk)
    assert body["warranty_info"]["status"] == "active"


def test_billability_defaults_when_no_warranty(people, warranty_device):
    c = _client(people["marketing"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Out of cover repair", "category": "repair",
        "device": str(warranty_device.pk),
    }, format="json")
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["is_billable"] is True
    assert body["charge_to"] == "client"
    assert body["warranty"] is None


def test_billability_vendor_when_supplier_warranty_active(people, warranty_device):
    _make_warranty(warranty_device, wtype="client")
    _make_warranty(warranty_device, wtype="supplier")
    c = _client(people["marketing"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Module burnt", "category": "repair",
        "device": str(warranty_device.pk),
    }, format="json")
    assert r.status_code == 201, r.content
    assert r.json()["charge_to"] == "vendor"


def test_explicit_billability_overrides_defaults(people, warranty_device):
    _make_warranty(warranty_device)
    c = _client(people["marketing"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Client-caused damage", "category": "repair",
        "device": str(warranty_device.pk),
        "is_billable": True, "charge_to": "client",
    }, format="json")
    assert r.status_code == 201, r.content
    assert r.json()["is_billable"] is True
    assert r.json()["charge_to"] == "client"


def _work_is_done(ticket_id, people):
    """The technician attends the ticket's job and Operations accepts it."""
    from apps.maintenance.models import MaintenanceSchedule
    from apps.maintenance.test_corrective import _to_review

    job = MaintenanceSchedule.objects.get(ticket_id=ticket_id)
    visit = _to_review({"job": job, "tech": people["tech"], "office": people["ops"]})
    r = _client(people["ops"]).post(f"/api/maintenance/visits/{visit.id}/review/", {"decision": "accepted"}, format="json")
    assert r.status_code == 200, r.content
    assert Ticket.objects.get(pk=ticket_id).status == "closed"


def test_work_under_cover_leaves_the_warranty_status_alone(people, warranty_device):
    """A claim is tracked on the claim; the cover itself is not moved.

    The claim's progress is the ticket's status, so the warranty keeps saying
    what it has always said about the asset's cover.
    """
    from apps.warranties.models import Warranty

    warranty = _make_warranty(warranty_device)
    c = _client(people["ops"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Claim: dead pixels", "category": "repair",
        "device": str(warranty_device.pk),
    }, format="json")
    assert r.status_code == 201, r.content
    warranty.refresh_from_db()
    assert warranty.status == Warranty.Status.ACTIVE

    _work_is_done(r.json()["id"], people)
    warranty.refresh_from_db()
    assert warranty.status == Warranty.Status.ACTIVE


def test_multi_asset_ticket(people, warranty_device):
    from apps.assets.models import Brand, Device, DeviceModel

    brand = Brand.objects.create(name="MABrand")
    dm = DeviceModel.objects.create(brand=brand, name="MA-1")
    second = Device.objects.create(device_model=dm, asset_code="AST-MA-2", serial_number="MA-2", status=Device.Status.ACTIVE)
    c = _client(people["ops"])
    r = c.post("/api/tickets/", {**_about(device=False),
        "title": "Predictive: adapters batch", "category": "predictive_maintenance",
        "devices": [str(warranty_device.pk), str(second.pk)],
    }, format="json")
    assert r.status_code == 201, r.content
    body = r.json()
    # Primary derived from the first linked asset; both linked.
    assert body["device"] == str(warranty_device.pk)
    codes = {d["asset_code"] for d in body["devices_info"]}
    assert codes == {"AST-WTY-1", "AST-MA-2"}

    # ?device= matches via the M2M for the second asset too.
    listing = c.get("/api/tickets/", {"device": str(second.pk)})
    assert listing.status_code == 200
    assert listing.json()["count"] == 1


def test_warranty_must_belong_to_ticket_device(people, warranty_device):
    from apps.assets.models import Brand, Device, DeviceModel

    foreign_brand = Brand.objects.create(name="ForeignBrand")
    foreign_dm = DeviceModel.objects.create(brand=foreign_brand, name="F-1")
    foreign_device = Device.objects.create(
        device_model=foreign_dm, asset_code="AST-F-1", serial_number="F-1",
        status=Device.Status.ACTIVE,
    )
    foreign_warranty = _make_warranty(foreign_device)
    c = _client(people["tech"])
    r = c.post("/api/tickets/", {**_about(), 
        "title": "Hijack attempt", "category": "repair",
        "device": str(warranty_device.pk), "warranty": str(foreign_warranty.pk),
    }, format="json")
    assert r.status_code == 400
    assert "warranty" in r.json()
    foreign_warranty.refresh_from_db()
    assert foreign_warranty.status == "active"


def test_device_filter_rejects_malformed_uuid(people):
    r = _client(people["ops"]).get("/api/tickets/", {"device": "not-a-uuid"})
    assert r.status_code == 400


def test_claiming_again_still_leaves_the_warranty_alone(people, warranty_device):
    """A fault that comes back is a second claim on the same cover."""
    from apps.warranties.models import Warranty

    warranty = _make_warranty(warranty_device)
    c = _client(people["ops"])
    claim = {**_about(), "title": "Claim cycle", "category": "repair", "device": str(warranty_device.pk)}
    _work_is_done(c.post("/api/tickets/", claim, format="json").json()["id"], people)
    r = c.post("/api/tickets/", claim, format="json")
    assert r.status_code == 201, r.content
    assert r.json()["warranty"] == str(warranty.pk)
    warranty.refresh_from_db()
    assert warranty.status == Warranty.Status.ACTIVE


def test_update_keeps_primary_device_linked(people, warranty_device):
    from apps.assets.models import Brand, Device, DeviceModel

    c = _client(people["ops"])
    ticket_id = c.post("/api/tickets/", {**_about(), 
        "title": "Sync check", "category": "inspection",
        "device": str(warranty_device.pk),
    }, format="json").json()["id"]
    brand = Brand.objects.create(name="SyncBrand")
    dm = DeviceModel.objects.create(brand=brand, name="S-1")
    new_primary = Device.objects.create(device_model=dm, asset_code="AST-S-1", serial_number="S-1", status=Device.Status.ACTIVE)
    r = c.patch(f"/api/tickets/{ticket_id}/", {"device": str(new_primary.pk)}, format="json")
    assert r.status_code == 200, r.content
    codes = {d["asset_code"] for d in r.json()["devices_info"]}
    assert "AST-S-1" in codes


# ── Excel export (XC-01) ──────────────────────────────────────────────

import io as _io

from openpyxl import load_workbook as _load_workbook

from apps.accounts.models import AuditLog as _AuditLog

XLSX_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _sheet_rows(resp):
    wb = _load_workbook(_io.BytesIO(resp.content), read_only=True)
    return [list(row) for row in wb.active.iter_rows(values_only=True)]


@pytest.mark.django_db
def test_tickets_export_happy_path(people):
    Ticket.objects.create(title="Export A", reported_by=people["ops"], priority="high")
    Ticket.objects.create(title="Export B", reported_by=people["ops"])

    resp = _client(people["ops"]).get("/api/tickets/export/")
    assert resp.status_code == 200, resp.content
    assert resp["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    rows = _sheet_rows(resp)
    assert rows[0][:3] == ["Ticket #", "Title", "Category"]
    titles = {r[1] for r in rows[1:]}
    assert {"Export A", "Export B"} <= titles

    log = _AuditLog.objects.filter(action="export", resource_type="ticket").latest("created_at")
    assert log.detail["count"] == len(rows) - 1
    assert log.user_id == people["ops"].id


@pytest.mark.django_db
def test_tickets_export_role_scoped_for_technician(people):
    Ticket.objects.create(title="Not mine", reported_by=people["ops"])
    Ticket.objects.create(title="Assigned to me", reported_by=people["ops"], assigned_to=people["tech"])

    resp = _client(people["tech"]).get("/api/tickets/export/")
    assert resp.status_code == 200, resp.content
    rows = _sheet_rows(resp)
    titles = [r[1] for r in rows[1:]]
    assert titles == ["Assigned to me"]

    log = _AuditLog.objects.filter(action="export", resource_type="ticket").latest("created_at")
    assert log.detail["count"] == 1


@pytest.mark.django_db
def test_tickets_export_applies_filters(people):
    Ticket.objects.create(title="Critical one", reported_by=people["ops"], priority="critical")
    Ticket.objects.create(title="Low one", reported_by=people["ops"], priority="low")

    resp = _client(people["ops"]).get("/api/tickets/export/", {"priority": "critical"})
    assert resp.status_code == 200, resp.content
    rows = _sheet_rows(resp)
    assert [r[1] for r in rows[1:]] == ["Critical one"]

    log = _AuditLog.objects.filter(action="export", resource_type="ticket").latest("created_at")
    assert log.detail["params"] == {"priority": "critical"}


# ── Wave 5: ?flag= drill-downs + search parity ────────────────────────


@pytest.fixture
def flag_tickets(people):
    """One ticket per drill-down bucket plus near-miss decoys.

    response_due_at/due_date are passed explicitly so the SLA auto-stamp
    on create never puts a decoy into a bucket by accident.
    """
    now = timezone.now()
    future = now + timedelta(hours=8)
    today = timezone.localdate()
    ops, tech = people["ops"], people["tech"]

    def mk(title, **kw):
        kw.setdefault("response_due_at", future)
        kw.setdefault("due_date", today + timedelta(days=5))
        return Ticket.objects.create(title=title, reported_by=ops, **kw)

    return {
        "unassigned_open": mk("Flag unassigned"),
        "unassigned_closed": mk("Flag unassigned closed", status="closed"),
        "assigned_fresh": mk("Flag assigned fresh", assigned_to=tech),
        "escalated": mk("Flag escalated", assigned_to=tech, escalated=True),
        "response_overdue": mk(
            "Flag response overdue", assigned_to=tech,
            response_due_at=now - timedelta(hours=2),
        ),
        "past_due": mk(
            "Flag past due", assigned_to=tech, status="in_progress",
            due_date=today - timedelta(days=1),
        ),
        "past_due_closed": mk(
            "Flag past due closed", status="closed", due_date=today - timedelta(days=1),
        ),
        "past_due_approved": mk(
            "Flag past due approved", assigned_to=tech, status="approved",
            due_date=today - timedelta(days=1),
        ),
        "in_review": mk("Flag in review", assigned_to=tech, status="pending_review"),
    }


@pytest.mark.django_db
def test_ticket_flag_buckets(people, flag_tickets):
    c = _client(people["ops"])

    def titles(flag):
        r = c.get("/api/tickets/", {"flag": flag, "page_size": 100})
        assert r.status_code == 200, r.content
        return {row["title"] for row in r.data["results"]}

    assert titles("unassigned") == {"Flag unassigned"}
    assert titles("sla_breached") == {"Flag escalated", "Flag response overdue"}
    assert titles("past_due") == {"Flag past due"}
    assert titles("in_review") == {"Flag in review"}

    # Unknown values are ignored — the full ledger comes back.
    r = c.get("/api/tickets/", {"flag": "bogus", "page_size": 100})
    assert len(r.data["results"]) == len(flag_tickets)


@pytest.mark.django_db
def test_ticket_flag_applies_to_export(people, flag_tickets):
    resp = _client(people["ops"]).get("/api/tickets/export/", {"flag": "sla_breached"})
    assert resp.status_code == 200, resp.content
    rows = _sheet_rows(resp)
    assert {r[1] for r in rows[1:]} == {"Flag escalated", "Flag response overdue"}

    log = _AuditLog.objects.filter(action="export", resource_type="ticket").latest("created_at")
    assert log.detail == {"count": 2, "params": {"flag": "sla_breached"}}


@pytest.mark.django_db
def test_ticket_search_by_site_and_assignee_names(people):
    from apps.sites.models import Site

    site = Site.objects.create(name="Flagship Mall", city="Karachi")
    assignee = User.objects.create_user(
        username="wf-search-tech", password="x", role="technician",
        first_name="Farhan", last_name="Fixer",
    )
    Ticket.objects.create(title="Search hit", reported_by=people["ops"], site=site, assigned_to=assignee)
    Ticket.objects.create(title="Search miss", reported_by=people["ops"])

    c = _client(people["ops"])
    for term in ("Flagship Mall", "Farhan", "Fixer"):
        r = c.get("/api/tickets/", {"search": term, "page_size": 100})
        assert r.status_code == 200, r.content
        titles = {row["title"] for row in r.data["results"]}
        assert titles == {"Search hit"}, term


# ── Vendor access (XC-04) ─────────────────────────────────────────────


@pytest.fixture
def vendor_setup(db, people):
    """Two suppliers, a vendor login for each, and one ticket assigned to A."""
    supplier_a = Supplier.objects.create(name="Vendor A")
    supplier_b = Supplier.objects.create(name="Vendor B")
    vendor_a = User.objects.create_user(username="wf-vendor-a", password="x", role="vendor", supplier=supplier_a)
    vendor_b = User.objects.create_user(username="wf-vendor-b", password="x", role="vendor", supplier=supplier_b)
    vendor_none = User.objects.create_user(username="wf-vendor-none", password="x", role="vendor")

    c_mkt, c_ops = _client(people["marketing"]), _client(people["ops"])
    assigned_id = _own_steps(people["marketing"], title="vendor job")
    r = c_ops.post(f"/api/tickets/{assigned_id}/assign/", {"assigned_vendor": str(supplier_a.id)}, format="json")
    assert r.status_code == 200, r.content
    other_id = c_mkt.post("/api/tickets/", {**_about(), "title": "internal job"}, format="json").json()["id"]
    return {
        "supplier_a": supplier_a, "supplier_b": supplier_b,
        "vendor_a": vendor_a, "vendor_b": vendor_b, "vendor_none": vendor_none,
        "assigned_id": assigned_id, "other_id": other_id,
    }


@pytest.mark.django_db
def test_vendor_sees_only_own_supplier_tickets(vendor_setup):
    r = _client(vendor_setup["vendor_a"]).get("/api/tickets/")
    assert r.status_code == 200
    assert [row["id"] for row in r.data["results"]] == [vendor_setup["assigned_id"]]

    # Other supplier's vendor sees nothing; unlinked vendor login sees nothing.
    assert _client(vendor_setup["vendor_b"]).get("/api/tickets/").data["count"] == 0
    assert _client(vendor_setup["vendor_none"]).get("/api/tickets/").data["count"] == 0


@pytest.mark.django_db
def test_vendor_workflow_on_assigned_ticket(vendor_setup):
    c = _client(vendor_setup["vendor_a"])
    tid = vendor_setup["assigned_id"]

    # Vendor counts as the assignee: start work, comment, submit completion.
    assert c.post(f"/api/tickets/{tid}/transition/", {"status": "in_progress"}, format="json").status_code == 200
    r = c.post(f"/api/tickets/{tid}/comments/", {"content": "on site now"}, format="json")
    assert r.status_code == 201, r.content
    r = c.post(
        f"/api/tickets/{tid}/submit-completion/",
        {"completion_notes": "Panel swapped", "images": [_png()]},
        format="multipart",
    )
    assert r.status_code == 200, r.content
    t = Ticket.objects.get(pk=tid)
    assert t.status == "pending_review"
    assert t.completed_by_id == vendor_setup["vendor_a"].id


@pytest.mark.django_db
def test_vendor_blocked_on_other_tickets(vendor_setup):
    other = vendor_setup["other_id"]
    for user in (vendor_setup["vendor_b"], vendor_setup["vendor_a"]):
        c = _client(user)
        # Out-of-scope tickets are invisible → 404 (never 200).
        assert c.get(f"/api/tickets/{other}/").status_code == 404
        assert c.post(f"/api/tickets/{other}/transition/", {"status": "in_progress"}, format="json").status_code in (403, 404)
        r = c.post(
            f"/api/tickets/{other}/submit-completion/",
            {"completion_notes": "nope"}, format="multipart",
        )
        assert r.status_code in (403, 404)


@pytest.mark.django_db
def test_vendor_cannot_create_or_edit_tickets(vendor_setup):
    c = _client(vendor_setup["vendor_a"])
    assert c.post("/api/tickets/", {**_about(), "title": "vendor raised"}, format="json").status_code == 403
    r = c.patch(f"/api/tickets/{vendor_setup['assigned_id']}/", {"title": "renamed"}, format="json")
    assert r.status_code == 403
    # Nor does it write in the maintenance register.
    for path in ("schedules", "records", "record-photos"):
        assert c.post(f"/api/maintenance/{path}/", {}, format="json").status_code == 403, path


@pytest.mark.django_db
def test_a_ticket_says_what_it_is_about(people):
    """A title alone used to be enough, so tickets came in about nothing,
    as Other / Medium, and nothing downstream had anything to work from."""
    c = _client(people["ops"])
    bare = c.post("/api/tickets/", {"title": "something is wrong"}, format="json")
    assert bare.status_code == 400, bare.content
    assert set(bare.data) >= {"device", "category", "priority", "issue_type"}

    # Naming the assets in `devices` is naming the asset.
    from apps.assets.models import Device

    d1 = Device.objects.create(asset_code="AST-SAYS-1", serial_number="SAYS-1", status=Device.Status.ACTIVE)
    r = c.post("/api/tickets/", {
        "title": "two screens flicker", "category": "repair", "priority": "high",
        "issue_type": str(TicketIssueType.objects.first().id),
        "devices": [str(d1.pk)],
    }, format="json")
    assert r.status_code == 201, r.content
    assert str(r.data["device"]) == str(d1.pk)


@pytest.mark.django_db
def test_a_typed_comment_is_kept_with_or_without_a_photo(people, warranty_device):
    """A comment's text was dropped on the way in (the field was read-only),
    so a photo with a caption was refused as empty and text alone saved blank."""
    from django.core.files.uploadedfile import SimpleUploadedFile
    from apps.tickets.models import TicketIssueType
    kind, _ = TicketIssueType.objects.get_or_create(name="General Fault")
    c = _client(people["ops"])
    r = c.post("/api/tickets/", {"title": "Comment check", "device": str(warranty_device.pk), "issue_type": str(kind.id),
                                 "priority": "high", "category": "repair", "description": "x"}, format="json")
    assert r.status_code == 201, r.content
    tid = r.data["id"]
    r = c.post(f"/api/tickets/{tid}/comments/", {"content": "Why is this not solved yet?"}, format="json")
    assert r.status_code == 201 and r.data["content"] == "Why is this not solved yet?", r.content
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    png = SimpleUploadedFile("shot.png", buf.getvalue(), content_type="image/png")
    r = c.post(f"/api/tickets/{tid}/comments/", {"content": "see photo", "image": png}, format="multipart")
    assert r.status_code == 201 and r.data["content"] == "see photo" and r.data["image"], r.content
    r = c.post(f"/api/tickets/{tid}/comments/", {"content": ""}, format="json")
    assert r.status_code == 400
