"""The corrective lifecycle: who may move it, and what each move needs.

A fault is raised as a ticket and worked as a job. These cover the four
things the overhaul was for: the moves are legal only from the right state,
only the right person may make them, a visit cannot be started or finished
without its evidence, and a ticket cannot be raised on an asset that is not
in service.
"""
import io
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.assets.models import AssetType, Device
from apps.maintenance.models import MaintenanceSchedule, MaintenanceVisit
from apps.tickets.models import Ticket, TicketIssueType


def _client(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def _png(tag=""):
    # A one-pixel PNG: enough for ImageField to accept it. Two calls with the
    # same tag are the same bytes; a different tag is a different photograph
    # (an After photo that is the Before photo again is refused).
    import base64
    import zlib

    head = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGMAAQAABQABDQottA==")
    iend = base64.b64decode("AAAAAElFTkSuQmCC")
    text = b"Comment" + bytes(1) + tag.encode()
    chunk = len(text).to_bytes(4, "big") + b"tEXt" + text + zlib.crc32(b"tEXt" + text).to_bytes(4, "big")
    return SimpleUploadedFile(
        "shot.png", head + (chunk if tag else b"") + iend, content_type="image/png",
    )


@pytest.fixture
def team(db):
    return {
        "office": User.objects.create_user(username="cm-ops", password="x", role="ops_manager"),
        "tech": User.objects.create_user(username="cm-tech", password="x", role="technician", is_field_staff=True),
        "other": User.objects.create_user(username="cm-other", password="x", role="technician", is_field_staff=True),
    }


@pytest.fixture
def live_asset(db):
    kind = AssetType.objects.create(name="CM Screen")
    return Device.objects.create(
        asset_type=kind, asset_code="AST-CM-LIVE", status=Device.Status.ACTIVE,
    )


@pytest.fixture
def fault(db, team, live_asset):
    """A ticket raised on a working asset, and the job it caused."""
    kind, _ = TicketIssueType.objects.get_or_create(name="CM Fault")
    r = _client(team["office"]).post("/api/tickets/", {
        "title": "Panel dark", "device": str(live_asset.id),
        "issue_type": str(kind.id), "category": "repair", "priority": "high",
    }, format="json")
    assert r.status_code == 201, r.content
    ticket = Ticket.objects.get(pk=r.data["id"])
    job = MaintenanceSchedule.objects.get(ticket=ticket, maintenance_type="corrective")
    return {"ticket": ticket, "job": job, **team}


# ── Raising ──────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_a_ticket_is_raised_on_an_asset_that_is_in_service(team, live_asset):
    kind, _ = TicketIssueType.objects.get_or_create(name="CM Fault")
    body = {"title": "x", "issue_type": str(kind.id), "category": "repair", "priority": "high"}
    c = _client(team["office"])

    for state in (Device.Status.PROCURED, Device.Status.IN_STOCK, Device.Status.DECOMMISSIONED):
        live_asset.status = state
        live_asset.save(update_fields=["status"])
        r = c.post("/api/tickets/", {**body, "device": str(live_asset.id)}, format="json")
        assert r.status_code == 400, (state, r.content)
        assert "in use" in str(r.data["device"])

    live_asset.status = Device.Status.ACTIVE
    live_asset.save(update_fields=["status"])
    first = c.post("/api/tickets/", {**body, "device": str(live_asset.id)}, format="json")
    assert first.status_code == 201, first.content

    # Out of service for the fault that is already open: a second report of
    # the same thing is refused, and told where the first one is.
    live_asset.refresh_from_db()
    assert live_asset.status == Device.Status.UNDER_MAINTENANCE
    again = c.post("/api/tickets/", {**body, "device": str(live_asset.id)}, format="json")
    assert again.status_code == 400, again.content
    assert first.data["ticket_number"] in str(again.data["device"])

    # But under maintenance on its own is no bar: a scheduled clean does not
    # mean the screen is not broken. With the fault closed, it reports again.
    from apps.tickets.models import Ticket as _T

    t = _T.objects.get(pk=first.data["id"])
    t.status = _T.Status.CLOSED
    t.save(update_fields=["status"])
    live_asset.status = Device.Status.UNDER_MAINTENANCE
    live_asset.save(update_fields=["status"])
    assert c.post("/api/tickets/", {**body, "device": str(live_asset.id)},
                  format="json").status_code == 201


@pytest.mark.django_db
def test_raising_a_ticket_opens_one_job_in_step_with_it(fault):
    """The job used to be born In Process while the ticket said Open."""
    assert fault["ticket"].status == Ticket.Status.OPEN
    assert fault["job"].status == MaintenanceSchedule.Status.PENDING
    assert fault["job"].ticket_id == fault["ticket"].pk


# ── The state machine, and who may turn it ───────────────────────────────

@pytest.mark.django_db
def test_only_the_office_assigns_and_only_from_the_right_state(fault):
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    url = f"/api/maintenance/schedules/{job.id}/assign/"
    body = {"technician": str(tech.id), "due_date": str(timezone.localdate())}

    assert _client(tech).post(url, body, format="json").status_code == 403

    r = _client(office).post(url, body, format="json")
    assert r.status_code == 200, r.content
    assert r.data["sequence"] == 1 and r.data["status"] == "planned"
    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.ASSIGNED

    # Nobody has set off, so assigning again moves the same visit.
    r = _client(office).post(url, {**body, "technician": str(fault["other"].id)}, format="json")
    assert r.status_code == 200 and r.data["sequence"] == 1
    assert job.visits.count() == 1


@pytest.mark.django_db
def test_a_visit_cannot_start_without_its_technician_or_a_before_photo(fault):
    job, tech, office, other = fault["job"], fault["tech"], fault["office"], fault["other"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    start = f"/api/maintenance/visits/{visit.id}/start/"

    # Somebody else's visit.
    assert _client(other).post(start, {}, format="json").status_code == 403
    # No photograph of what was found.
    r = _client(tech).post(start, {}, format="json")
    assert r.status_code == 400 and "BEFORE photo" in str(r.data["detail"])

    up = _client(tech).post(
        f"/api/maintenance/visits/{visit.id}/photos/",
        {"kind": "before", "image": _png()}, format="multipart",
    )
    assert up.status_code == 201, up.content
    assert str(up.data[0]["taken_by"]) == str(tech.id) and up.data[0]["taken_at"]

    r = _client(tech).post(start, {}, format="json")
    assert r.status_code == 200, r.content
    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.IN_PROGRESS


@pytest.mark.django_db
def test_a_visit_cannot_complete_without_an_after_photo_or_feedback(fault):
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    photos = f"/api/maintenance/visits/{visit.id}/photos/"
    done = f"/api/maintenance/visits/{visit.id}/complete/"

    # Not started: "Complete" used to be clickable here. The state machine
    # turns it away before the visit's own checks are even reached.
    r = _client(tech).post(done, {"resolved": True}, format="json")
    assert r.status_code == 400
    assert "not a state to complete from" in str(r.data["detail"])

    _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")

    r = _client(tech).post(done, {"resolved": True}, format="json")
    assert r.status_code == 400 and "AFTER photo" in str(r.data["detail"])

    _client(tech).post(photos, {"kind": "after", "image": _png("after")}, format="multipart")
    # "Not fixed" has to say why.
    r = _client(tech).post(done, {"resolved": False}, format="json")
    assert r.status_code == 400 and "remarks" in r.data

    r = _client(tech).post(done, {"resolved": True, "remarks": "Driver board swapped"}, format="json")
    assert r.status_code == 200, r.content
    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.PENDING_REVIEW
    visit.refresh_from_db()
    assert visit.resolved is True and visit.status == MaintenanceVisit.Status.AWAITING_REVIEW


@pytest.mark.django_db
def test_a_super_admin_may_do_what_the_technician_does(fault):
    """It holds every role's rights, so it was odd to be locked out of this.

    The work still belongs to the technician it was given to — this is only
    about who is allowed to press the button.
    """
    job, tech = fault["job"], fault["tech"]
    boss = User.objects.create_user(username="cm-boss", password="x", role="super_admin")
    _client(fault["office"]).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    photos = f"/api/maintenance/visits/{visit.id}/photos/"

    assert _client(boss).post(photos, {"kind": "before", "image": _png()},
                              format="multipart").status_code == 201
    assert _client(boss).post(f"/api/maintenance/visits/{visit.id}/start/",
                              {}, format="json").status_code == 200
    assert _client(boss).post(photos, {"kind": "after", "image": _png("after")},
                              format="multipart").status_code == 201
    r = _client(boss).post(f"/api/maintenance/visits/{visit.id}/complete/",
                           {"resolved": True, "remarks": "seen to"}, format="json")
    assert r.status_code == 200, r.content

    visit.refresh_from_db()
    assert visit.status == MaintenanceVisit.Status.AWAITING_REVIEW
    assert visit.assigned_to_id == tech.pk, "the visit is still the technician's"


def _to_review(fault):
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.order_by("-sequence").first()
    p = f"/api/maintenance/visits/{visit.id}/photos/"
    _client(tech).post(p, {"kind": "before", "image": _png()}, format="multipart")
    _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    _client(tech).post(p, {"kind": "after", "image": _png("after")}, format="multipart")
    _client(tech).post(
        f"/api/maintenance/visits/{visit.id}/complete/",
        {"resolved": True, "remarks": "done"}, format="json",
    )
    return visit


@pytest.mark.django_db
def test_the_office_accepts_and_the_ticket_closes(fault):
    visit = _to_review(fault)
    url = f"/api/maintenance/visits/{visit.id}/review/"

    assert _client(fault["tech"]).post(url, {"decision": "accepted"}, format="json").status_code == 403

    r = _client(fault["office"]).post(url, {"decision": "accepted"}, format="json")
    assert r.status_code == 200, r.content
    fault["ticket"].refresh_from_db()
    fault["job"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.CLOSED
    assert fault["job"].status == MaintenanceSchedule.Status.COMPLETED


@pytest.mark.django_db
def test_unresolved_opens_the_next_visit_on_the_same_ticket(fault):
    visit = _to_review(fault)
    url = f"/api/maintenance/visits/{visit.id}/review/"
    office, other = fault["office"], fault["other"]

    # The reason, the technician and the date are one decision.
    for missing in (
        {"decision": "unresolved"},
        {"decision": "unresolved", "reason": "Driver board is on order"},
        {"decision": "unresolved", "reason": "Driver board is on order", "technician": str(other.id)},
    ):
        assert _client(office).post(url, missing, format="json").status_code == 400
    # The reason is written out, so whitespace is not a reason.
    assert _client(office).post(url, {
        "decision": "unresolved", "reason": "   ",
        "technician": str(other.id), "next_due": str(timezone.localdate()),
    }, format="json").status_code == 400

    r = _client(office).post(url, {
        "decision": "unresolved", "reason": "Driver board is on order",
        "technician": str(other.id), "next_due": str(timezone.localdate()),
    }, format="json")
    assert r.status_code == 200, r.content
    assert r.data["sequence"] == 2 and str(r.data["assigned_to"]) == str(other.id)

    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.ASSIGNED
    assert fault["job"].visits.count() == 2
    visit.refresh_from_db()
    assert visit.review_decision == MaintenanceVisit.Review.UNRESOLVED
    assert visit.review_reason == "Driver board is on order" and visit.reviewed_by_id == office.pk


@pytest.mark.django_db
def test_the_clients_are_told_what_may_be_done(fault):
    """Web and mobile render from this rather than keeping their own list."""
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    detail = f"/api/maintenance/schedules/{job.id}/"

    assert _client(office).get(detail).data["allowed_actions"] == ["assign", "cancel"]
    assert _client(tech).get(detail).data["allowed_actions"] == []

    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    # Still no before photo, so the technician is offered nothing.
    assert "start" not in _client(tech).get(detail).data["allowed_actions"]
    _client(tech).post(
        f"/api/maintenance/visits/{visit.id}/photos/",
        {"kind": "before", "image": _png()}, format="multipart",
    )
    assert "start" in _client(tech).get(detail).data["allowed_actions"]


@pytest.mark.django_db
def test_a_ticket_no_longer_carries_its_own_copy_of_the_work(fault):
    """Assigning on the ticket is what let one repair hold two assignees."""
    for step, body in {
        "assign": {"assigned_to": str(fault["tech"].id)},
        "transition": {"status": "closed"},
        "review": {"action": "approve"},
    }.items():
        r = _client(fault["office"]).post(f"/api/tickets/{fault['ticket'].id}/{step}/", body, format="json")
        assert r.status_code == 409, (step, r.content)
        assert "maintenance job" in str(r.data["detail"])


@pytest.mark.django_db
def test_cancelling_needs_a_reason_and_releases_the_asset(fault):
    job, office = fault["job"], fault["office"]
    url = f"/api/maintenance/schedules/{job.id}/cancel/"

    assert _client(fault["tech"]).post(url, {"reason": "no"}, format="json").status_code == 403
    assert _client(office).post(url, {}, format="json").status_code == 400

    r = _client(office).post(url, {"reason": "Duplicate of an earlier call"}, format="json")
    assert r.status_code == 200, r.content
    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.CANCELLED
    job.device.refresh_from_db()
    assert job.device.status == Device.Status.ACTIVE


@pytest.mark.django_db
def test_a_round_is_worked_the_same_way_without_a_ticket(team):
    """One panel, one set of steps — and no ticket state machine behind it.

    A round is assigned, photographed, started, handed in and accepted
    exactly as a breakdown is. What it does not have is a ticket: nothing
    here moves one, and the two moves that only make sense for a fault —
    sending work back, and cancelling the job — are never offered.
    """
    kind = AssetType.objects.create(name="PM Kind")
    device = Device.objects.create(asset_type=kind, asset_code="AST-PM-1", status=Device.Status.ACTIVE)
    job = MaintenanceSchedule.objects.create(
        title="Monthly clean", device=device, maintenance_type="preventive",
        frequency="monthly", start_date=timezone.localdate(), next_due=timezone.localdate(),
        assigned_to=team["tech"],
    )
    visit = job.open_visit()
    assert visit.status == MaintenanceVisit.Status.PLANNED
    office, tech = team["office"], team["tech"]
    url = f"/api/maintenance/visits/{visit.id}"

    def offered(who):
        return _client(who).get(f"/api/maintenance/schedules/{job.id}/").data["allowed_actions"]

    # Nobody has been given it yet, so only the office has a move.
    assert offered(office) == ["assign"]
    r = _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id)}, format="json")
    assert r.status_code == 200, r.content

    # Starting needs the photograph, the same as a breakdown.
    bare = _client(tech).post(f"{url}/start/", {}, format="json")
    assert bare.status_code == 400 and "BEFORE photo" in str(bare.data["detail"])
    _client(tech).post(f"{url}/photos/", {"kind": "before", "image": _png()}, format="multipart")
    assert offered(tech) == ["start"]
    assert _client(tech).post(f"{url}/start/", {}, format="json").status_code == 200

    # Handing it in needs the other photograph, and goes to the office.
    assert _client(tech).post(f"{url}/complete/", {}, format="json").status_code == 400
    # The photo alone is not the work done: what was done is written too.
    _client(tech).post(f"{url}/photos/", {"kind": "after", "image": _png("after")}, format="multipart")
    blank = _client(tech).post(f"{url}/complete/", {}, format="json")
    assert blank.status_code == 400 and "Work done" in str(blank.data["remarks"]), blank.content
    # The phone hands both in at once: the After photo carries the write-up,
    # and completion takes it as the remarks.
    r = _client(tech).post(f"{url}/photos/", {"kind": "after", "image": _png("after-2"), "notes": " Cleaned and checked "}, format="multipart")
    assert r.status_code == 201, r.content
    visit.refresh_from_db()
    assert visit.notes == "Cleaned and checked"
    r = _client(tech).post(f"{url}/complete/", {}, format="json")
    assert r.status_code == 200, r.content
    visit.refresh_from_db()
    assert visit.status == MaintenanceVisit.Status.AWAITING_REVIEW
    assert visit.remarks == "Cleaned and checked"

    # The office can send it back, with the same three things a breakdown
    # needs: a reason, somebody to go, and a day to go on.
    assert offered(office) == ["accept", "unresolved"]
    bare = _client(office).post(f"{url}/review/", {"decision": "unresolved"}, format="json")
    assert bare.status_code == 400 and "reason" in bare.data

    # Accepting writes the register and rolls the schedule on.
    was_due = job.next_due
    r = _client(office).post(f"{url}/review/", {"decision": "accepted"}, format="json")
    assert r.status_code == 200, r.content
    visit.refresh_from_db(); job.refresh_from_db()
    assert visit.status == MaintenanceVisit.Status.COMPLETED
    assert visit.record_id is not None and visit.record.notes == "Cleaned and checked"
    assert job.next_due > was_due, "the next round falls due after this one"
    assert job.visits.count() == 2, "and it is open to plan"


@pytest.mark.django_db
def test_a_visit_waits_for_the_parts_it_asked_for(fault):
    """Setting off without the part means a second trip and a half-done job."""
    line_id = _issued_line(fault, quantity=2, issue=False)
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    url = f"/api/maintenance/visits/{visit.id}"
    _client(tech).post(f"{url}/photos/", {"kind": "before", "image": _png()}, format="multipart")

    def offered():
        return _client(tech).get(f"/api/maintenance/schedules/{job.id}/").data["allowed_actions"]

    # Approved but still on the store's queue: not in hand, so not offered.
    assert "start" not in offered()
    r = _client(tech).post(f"{url}/start/", {}, format="json")
    assert r.status_code == 400 and "not issued yet" in str(r.data["detail"])

    # Once the store hands it over, the visit can go.
    from apps.maintenance.models import MaintenancePartRequest

    issuance = MaintenancePartRequest.objects.get(pk=line_id).issuance_request
    issuance.quantity_issued = 2
    issuance.sync_status()
    issuance.save()
    assert "start" in offered()
    assert _client(tech).post(f"{url}/start/", {}, format="json").status_code == 200


@pytest.mark.django_db
def test_a_round_the_office_is_not_happy_with_goes_back(team):
    """An unsatisfactory round is unsatisfactory whatever raised it."""
    from datetime import timedelta

    kind = AssetType.objects.create(name="PM Back")
    device = Device.objects.create(asset_type=kind, asset_code="AST-PM-2", status=Device.Status.ACTIVE)
    job = MaintenanceSchedule.objects.create(
        title="Quarterly clean", device=device, maintenance_type="preventive",
        frequency="monthly", start_date=timezone.localdate(), next_due=timezone.localdate(),
    )
    office, tech, other = team["office"], team["tech"], team["other"]
    _client(office).post(f"/api/maintenance/schedules/{job.id}/assign/",
                         {"technician": str(tech.id)}, format="json")
    visit = job.open_visit()
    url = f"/api/maintenance/visits/{visit.id}"
    _client(tech).post(f"{url}/photos/", {"kind": "before", "image": _png()}, format="multipart")
    _client(tech).post(f"{url}/start/", {}, format="json")
    _client(tech).post(f"{url}/photos/", {"kind": "after", "image": _png("after")}, format="multipart")
    _client(tech).post(f"{url}/complete/", {"remarks": "Wiped over"}, format="json")

    was_due = job.next_due
    again = timezone.localdate() + timedelta(days=3)
    r = _client(office).post(f"{url}/review/", {
        "decision": "unresolved", "reason": "Back of the panel was not touched",
        "technician": str(other.id), "next_due": str(again),
    }, format="json")
    assert r.status_code == 200, r.content
    assert r.data["sequence"] == 2 and str(r.data["assigned_to"]) == str(other.id)

    visit.refresh_from_db(); job.refresh_from_db()
    assert visit.review_decision == MaintenanceVisit.Review.UNRESOLVED
    assert visit.review_reason == "Back of the panel was not touched"
    # The trip still cost what it cost: a partial record, not a completed one.
    assert visit.record.status == "partial", "a round sent back is recorded as partial, never as done"
    assert job.next_due == again and job.next_due != was_due, (
        "the cycle has not been served, so it has not rolled"
    )
    assert job.visits.count() == 2


# ── What the store handed over comes back ────────────────────────────────

def _issued_line(fault, *, quantity, serials=None, unique=False, issue=True):
    """A line asked for, released, and — unless told otherwise — handed over."""
    from apps.assets.models import MaterialType
    from apps.inventory.models import InventoryItem

    body = {"schedule": str(fault["job"].id), "quantity_requested": quantity,
            "name": "Spare"}
    if unique:
        from apps.inventory.models import InventoryUnitType

        body["unit_type"] = str(InventoryUnitType.objects.create(
            type_code="CM-UNIT", name="CM Unit", unit="piece",
        ).pk)
    else:
        material = MaterialType.objects.get_or_create(name="CM Cable", unit="meter")[0]
        body["item"] = str(InventoryItem.objects.create(
            material_type=material, quantity=100).pk)

    asked = _client(fault["tech"]).post(
        "/api/maintenance/part-requests/", body, format="json")
    assert asked.status_code == 201, asked.content
    answered = _client(fault["office"]).post(
        f"/api/maintenance/part-requests/{asked.data['id']}/decide/",
        {"approve": True, "quantity": quantity}, format="json")
    assert answered.status_code == 200, answered.content

    from apps.maintenance.models import MaintenancePartRequest

    line = MaintenancePartRequest.objects.get(pk=asked.data["id"])
    if not issue:
        return str(line.pk)
    issuance = line.issuance_request
    issuance.quantity_issued = quantity
    issuance.issued_serials = serials or []
    issuance.sync_status()
    issuance.save()
    return str(line.pk)


def _ready_to_finish(fault):
    """A visit started and photographed at both ends, waiting to be closed."""
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.order_by("-sequence").first()
    p = f"/api/maintenance/visits/{visit.id}/photos/"
    _client(tech).post(p, {"kind": "before", "image": _png()}, format="multipart")
    _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    _client(tech).post(p, {"kind": "after", "image": _png("after")}, format="multipart")
    return visit


@pytest.mark.django_db
def test_a_visit_cannot_be_signed_off_leaving_issued_parts_unaccounted(fault):
    """The difference between issued and used is not nothing — it is missing.

    The technician may end the work and check out first: the field app asks
    for the leftovers afterwards, at the store. The office cannot accept the
    visit until they have been counted."""
    from apps.inventory.models import GoodsReceipt
    from apps.maintenance.models import MaintenancePartRequest

    line_id = _issued_line(fault, quantity=10)
    visit = _ready_to_finish(fault)

    ended = _client(fault["tech"]).post(
        f"/api/maintenance/visits/{visit.id}/complete/",
        {"resolved": True, "remarks": "done"}, format="json")
    assert ended.status_code == 200, ended.content

    review = f"/api/maintenance/visits/{visit.id}/review/"
    early = _client(fault["office"]).post(review, {"decision": "accepted"}, format="json")
    assert early.status_code == 400 and "has not yet said how much was used" in str(early.data["detail"]), early.content

    # Somebody else's technician cannot return them.
    other = _client(fault["other"]).post(
        f"/api/maintenance/visits/{visit.id}/return-parts/",
        {"parts_settlement": [{"part_request": line_id, "used": 6}]}, format="json")
    assert other.status_code == 403, other.content

    back = _client(fault["tech"]).post(
        f"/api/maintenance/visits/{visit.id}/return-parts/",
        {"parts_settlement": [{"part_request": line_id, "used": 6}]}, format="json")
    assert back.status_code == 200, back.content
    receipt = GoodsReceipt.objects.get(source=GoodsReceipt.Source.MAINTENANCE_RETURN)
    assert back.data["return_grn"] == receipt.grn_number
    line = MaintenancePartRequest.objects.get(pk=line_id)
    assert (line.quantity_used, line.quantity_returned) == (6, 4)

    # Counted once: a second return of the same line is refused.
    again = _client(fault["tech"]).post(
        f"/api/maintenance/visits/{visit.id}/return-parts/",
        {"parts_settlement": [{"part_request": line_id, "used": 6}]}, format="json")
    assert again.status_code == 400, again.content

    ok = _client(fault["office"]).post(review, {"decision": "accepted"}, format="json")
    assert ok.status_code == 200, ok.content


@pytest.mark.django_db
def test_what_a_corrective_visit_did_not_use_goes_back_to_receiving(fault):
    from apps.inventory.models import GoodsReceipt, GoodsReceiptLine
    from apps.maintenance.models import MaintenancePartRequest

    line_id = _issued_line(fault, quantity=10)
    visit = _ready_to_finish(fault)

    r = _client(fault["tech"]).post(
        f"/api/maintenance/visits/{visit.id}/complete/",
        {"resolved": True, "remarks": "Swapped the cable",
         "parts_settlement": [{"part_request": line_id, "used": 6}]},
        format="json")
    assert r.status_code == 200, r.content

    line = MaintenancePartRequest.objects.get(pk=line_id)
    assert (line.quantity_used, line.quantity_returned) == (6, 4)
    assert line.visit_id == visit.pk

    receipt = GoodsReceipt.objects.get(source=GoodsReceipt.Source.MAINTENANCE_RETURN)
    assert r.data["return_grn"] == receipt.grn_number, "the technician is told where it went"
    assert line.return_reference == receipt.grn_number
    back = receipt.lines.get()
    assert back.quantity == 4
    assert back.inspection_status == GoodsReceiptLine.Inspection.PENDING, (
        "a returned part waits for inspection like any delivery"
    )


@pytest.mark.django_db
def test_returned_units_come_back_by_serial_number(fault):
    """Four of a kind is a count; four tracked units are four things."""
    from apps.maintenance.models import MaintenancePartRequest

    line_id = _issued_line(fault, quantity=3, serials=["SN-1", "SN-2", "SN-3"], unique=True)
    visit = _ready_to_finish(fault)
    url = f"/api/maintenance/visits/{visit.id}/complete/"
    body = {"resolved": True, "remarks": "One fitted"}

    # Two are coming back, so two have to be named.
    vague = _client(fault["tech"]).post(
        url, {**body, "parts_settlement": [{"part_request": line_id, "used": 1}]},
        format="json")
    assert vague.status_code == 400
    assert "serial number" in str(vague.data["parts_settlement"])

    # And they have to be ones that actually went out.
    stray = _client(fault["tech"]).post(
        url, {**body, "parts_settlement": [
            {"part_request": line_id, "used": 1, "serials": ["SN-2", "SN-9"]}]},
        format="json")
    assert stray.status_code == 400
    assert "SN-9" in str(stray.data["parts_settlement"])

    ok = _client(fault["tech"]).post(
        url, {**body, "parts_settlement": [
            {"part_request": line_id, "used": 1, "serials": ["SN-2", "SN-3"]}]},
        format="json")
    assert ok.status_code == 200, ok.content
    line = MaintenancePartRequest.objects.get(pk=line_id)
    assert (line.quantity_used, line.quantity_returned) == (1, 2)


@pytest.mark.django_db
def test_before_and_after_photos_are_the_technicians(fault):
    """BUG-08: the office could photograph a visit nobody had been sent on.
    Before and After belong to the technician on the visit; the office may
    only attach other material."""
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    visit = job.visits.get()
    photos = f"/api/maintenance/visits/{visit.id}/photos/"
    # Nobody sent yet: nothing to photograph.
    r = _client(office).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    assert r.status_code == 400 and "Assign" in r.data["detail"]
    _client(office).post(f"/api/maintenance/schedules/{job.id}/assign/",
                         {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json")
    assert _client(office).post(photos, {"kind": "before", "image": _png()}, format="multipart").status_code == 403
    assert _client(office).post(photos, {"kind": "other", "image": _png()}, format="multipart").status_code == 201
    assert _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart").status_code == 201


@pytest.mark.django_db
def test_assigning_the_corrective_job_assigns_the_ticket_and_tells_the_technician():
    """The job's technician becomes the ticket's technician; the ticket shows
    in their list and a ticket notification lands with a link to it."""
    from apps.notifications.models import Notification

    ops = User.objects.create_user(username="cj-ops", password="x", role="ops_manager")
    tech = User.objects.create_user(username="cj-tech", password="x", role="technician", is_field_staff=True)
    ticket = Ticket.objects.create(title="Screen flickers", description="x", reported_by=ops, status="open")
    job = MaintenanceSchedule.objects.create(title="Screen flickers", maintenance_type="corrective", ticket=ticket, status="pending", next_due=timezone.localdate())

    job.assigned_to = tech
    job.save()

    ticket.refresh_from_db()
    assert ticket.assigned_to_id == tech.id and ticket.assigned_at is not None
    # One notice, the job's, opening the job; the ticket does not shout too.
    notices = list(Notification.objects.filter(recipient=tech).order_by("created_at"))
    assert [x.notification_type for x in notices] == ["maintenance_reminder"]
    n = notices[0]
    assert n.link == f"/maintenance?schedule={job.pk}" and n.is_actionable and n.resolved_at is None
    # Starting the job answers the notice: it no longer waits on them.
    job.status = "in_process"
    job.save()
    n.refresh_from_db()
    assert n.resolved_at is not None

    mine = _client(tech).get("/api/tickets/")
    assert [t["id"] for t in (mine.data.get("results") or mine.data)] == [str(ticket.id)]


@pytest.mark.django_db
def test_the_field_acts_only_on_its_own_jobs():
    """A technician cannot ask for parts on, start, or move along a job given
    to a colleague; the supervisor can."""
    from apps.maintenance.models import MaintenancePartRequest

    sup = User.objects.create_user(username="own-sup", password="x", role="supervisor")
    mine = User.objects.create_user(username="own-me", password="x", role="technician", is_field_staff=True)
    other = User.objects.create_user(username="own-other", password="x", role="technician", is_field_staff=True)
    job = MaintenanceSchedule.objects.create(
        title="Colleague's job", maintenance_type="corrective", status="pending", next_due=timezone.localdate(), assigned_to=other,
    )
    me = _client(mine)
    r = me.post("/api/maintenance/part-requests/", {"schedule": str(job.pk), "name": "Cable", "quantity_requested": 1, "unit": "piece"}, format="json")
    assert r.status_code == 403, r.content
    assert "assigned to" in r.json()["detail"]
    assert not MaintenancePartRequest.objects.filter(schedule=job).exists()
    r = me.patch(f"/api/maintenance/schedules/{job.pk}/", {"status": "in_process"}, format="json")
    assert r.status_code == 403, r.content
    # The supervisor may; so may the technician on their own job.
    r = _client(sup).patch(f"/api/maintenance/schedules/{job.pk}/", {"status": "in_process"}, format="json")
    assert r.status_code == 200, r.content
    own = MaintenanceSchedule.objects.create(
        title="My job", maintenance_type="corrective", status="pending", next_due=timezone.localdate(), assigned_to=mine,
    )
    r = me.patch(f"/api/maintenance/schedules/{own.pk}/", {"status": "in_process"}, format="json")
    assert r.status_code == 200, r.content


@pytest.mark.django_db
def test_a_fresh_round_goes_to_the_standing_technician_and_tells_them():
    """Once a preventive round is done, the next one opens in the name of
    the schedule's technician - theirs unless a supervisor reassigns it -
    and they are told."""
    from datetime import timedelta

    tech = User.objects.create_user(username="round-tech", password="x", role="technician", is_field_staff=True)
    job = MaintenanceSchedule.objects.create(
        title="Monthly check", maintenance_type="preventive", frequency="monthly", status="active",
        next_due=timezone.localdate(), assigned_to=tech,
    )
    first = job.open_visit()
    assert first.assigned_to_id == tech.id and first.sequence == 1
    first.status = "completed"
    first.save()
    job.next_due = timezone.localdate() + timedelta(days=30)
    job.save()
    second = job.open_visit()
    job.refresh_from_db()
    assert second.sequence == 2 and second.assigned_to_id == tech.id
    assert job.assigned_to_id == tech.id
    from apps.notifications.models import Notification

    n = Notification.objects.get(recipient=tech, ref=f"maintenance-round:{second.pk}")
    assert n.link == f"/maintenance?schedule={job.pk}" and "Next round is yours" in n.title


@pytest.mark.django_db
def test_a_parts_request_is_answered_by_the_askers_own_supervisor_only():
    """Two supervisors side by side: the one the technician reports to may
    approve; the other sees no Approve and is refused if they try."""
    from apps.maintenance.models import MaintenancePartRequest

    head = User.objects.create_user(username="pr-head", password="x", role="ops_manager")
    own = User.objects.create_user(username="pr-own", password="x", role="supervisor", reports_to=head)
    lateral = User.objects.create_user(username="pr-lateral", password="x", role="supervisor", reports_to=head)
    tech = User.objects.create_user(username="pr-tech", password="x", role="technician", is_field_staff=True, reports_to=own)
    job = MaintenanceSchedule.objects.create(
        title="Round", maintenance_type="preventive", frequency="monthly", status="active",
        next_due=timezone.localdate(), assigned_to=tech,
    )
    from apps.assets.models import MaterialType
    from apps.inventory.models import InventoryItem

    stock = InventoryItem.objects.create(material_type=MaterialType.objects.create(name="PR Cable"), quantity=10)
    line = MaintenancePartRequest.objects.create(schedule=job, item=stock, quantity_requested=2, requested_by=tech)

    for who, may in ((lateral, False), (own, True), (head, True)):
        r = _client(who).get(f"/api/maintenance/part-requests/{line.pk}/")
        assert r.data["decidable_by_me"] is may, (who.username, r.data["decidable_by_me"])
    r = _client(lateral).post(f"/api/maintenance/part-requests/{line.pk}/decide/", {"approve": True, "quantity": 2}, format="json")
    assert r.status_code == 403 and "their own supervisor" in r.json()["detail"]
    r = _client(own).post(f"/api/maintenance/part-requests/{line.pk}/decide/", {"approve": True, "quantity": 2}, format="json")
    assert r.status_code == 200, r.content


@pytest.mark.django_db
def test_a_round_awaiting_review_offers_accept_to_the_technicians_own_line_only():
    """Waseem (the technician's supervisor) and the head above see Accept;
    a lateral supervisor does not, matching what the review endpoint allows."""
    from apps.maintenance import lifecycle

    head = User.objects.create_user(username="rv-head", password="x", role="ops_manager")
    own = User.objects.create_user(username="rv-own", password="x", role="supervisor", reports_to=head)
    lateral = User.objects.create_user(username="rv-lateral", password="x", role="supervisor", reports_to=head)
    tech = User.objects.create_user(username="rv-tech", password="x", role="technician", is_field_staff=True, reports_to=own)
    job = MaintenanceSchedule.objects.create(
        title="Round", maintenance_type="preventive", frequency="monthly", status="in_process",
        next_due=timezone.localdate(), assigned_to=tech,
    )
    visit = job.open_visit()
    visit.status = "awaiting_review"
    visit.save()
    assert "accept" in lifecycle.allowed_actions(job, own)
    assert "accept" in lifecycle.allowed_actions(job, head)
    assert "accept" not in lifecycle.allowed_actions(job, lateral)
    r = _client(lateral).post(f"/api/maintenance/visits/{visit.pk}/review/", {"accepted": True}, format="json")
    assert r.status_code == 403


@pytest.mark.django_db
def test_a_ticket_says_who_may_review_it():
    """The reporter and the technician's own reporting line may; a lateral
    supervisor may not - and the review endpoint agrees."""
    head = User.objects.create_user(username="tr-head", password="x", role="ops_manager")
    own = User.objects.create_user(username="tr-own", password="x", role="supervisor", reports_to=head)
    lateral = User.objects.create_user(username="tr-lateral", password="x", role="supervisor", reports_to=head)
    tech = User.objects.create_user(username="tr-tech", password="x", role="technician", is_field_staff=True, reports_to=own)
    ticket = Ticket.objects.create(title="Flicker", description="x", reported_by=head, status="pending_review", assigned_to=tech)
    for who, may in ((lateral, False), (own, True), (head, True)):
        r = _client(who).get(f"/api/tickets/{ticket.pk}/")
        assert r.status_code == 200 and r.data["reviewable_by_me"] is may, (who.username, r.status_code)


# ── From the site ────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_the_field_works_a_visit_from_the_site_it_is_clocked_in_at(fault, settings):
    """With the attendance gate on, a technician who has not checked in at the
    job's site cannot photograph, start or finish it."""
    from apps.attendance.models import AttendanceRecord
    from apps.sites.models import Site

    settings.FIELD_WORK_NEEDS_CHECK_IN = True
    job, tech, office = fault["job"], fault["tech"], fault["office"]
    here = Site.objects.create(name="Mall atrium", address="x")
    job.site = here
    job.save(update_fields=["site"])
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.order_by("-sequence").first()
    photos = f"/api/maintenance/visits/{visit.id}/photos/"

    away = _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    assert away.status_code == 403 and "Check in at Mall atrium" in str(away.data["detail"]), away.content

    AttendanceRecord.objects.create(user=tech, check_type="check_in", site=here)
    # On site, but the asset has not been scanned: still nothing opens.
    unscanned = _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    assert unscanned.status_code == 403 and "Scan the QR label" in str(unscanned.data["detail"]), unscanned.content
    verify = f"/api/maintenance/visits/{visit.id}/verify-asset/"
    wrong = _client(tech).post(verify, {"code": "AST-SOMEONE-ELSE"}, format="json")
    assert wrong.status_code == 400 and "not the asset this job is for" in str(wrong.data["detail"]), wrong.content
    right = _client(tech).post(verify, {"code": job.device.asset_code.lower()}, format="json")
    assert right.status_code == 200 and right.data["asset_verified_at"], right.content
    r = _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    assert r.status_code in (200, 201), r.content
    assert _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json").status_code == 200

    # Checked out again: the buttons close until the next check-in.
    AttendanceRecord.objects.create(user=tech, check_type="check_out", site=here)
    gone = _client(tech).post(photos, {"kind": "after", "image": _png("after")}, format="multipart")
    assert gone.status_code == 403, gone.content
    assert _client(tech).post(f"/api/maintenance/visits/{visit.id}/complete/",
                              {"resolved": True, "remarks": "done"}, format="json").status_code == 403


@pytest.mark.django_db
def test_a_job_is_listed_for_whoever_holds_its_open_visit(fault):
    """TKT-2026-00035: the job read Sharjeel while its open visit had gone to
    somebody else, so it sat in his job list with nothing he could do."""
    job, tech, other, office = fault["job"], fault["tech"], fault["other"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.order_by("-sequence").first()

    def listed(who):
        r = _client(office).get("/api/maintenance/schedules/", {"technician": str(who.id)})
        assert r.status_code == 200, r.content
        return [row["id"] for row in r.data["results"]]

    assert str(job.id) in listed(tech) and str(job.id) not in listed(other)

    # The office hands the visit itself to someone else: the job follows.
    r = _client(office).patch(f"/api/maintenance/visits/{visit.id}/", {"assigned_to": str(other.id)}, format="json")
    assert r.status_code == 200, r.content
    job.refresh_from_db()
    assert job.assigned_to_id == other.id
    assert str(job.id) in listed(other) and str(job.id) not in listed(tech)
    row = _client(office).get(f"/api/maintenance/schedules/{job.id}/").data
    assert row["current_technician"] == str(other.id)

    # Data that drifted before this fix: the list follows the visit, not the
    # job's stale name.
    MaintenanceVisit.objects.filter(pk=visit.pk).update(assigned_to=tech)
    assert str(job.id) in listed(tech) and str(job.id) not in listed(other)


# ── Bought on site ───────────────────────────────────────────────────────

def _upload(name, tag):
    return SimpleUploadedFile(name, _png(tag).read(), content_type="image/png")


@pytest.mark.django_db
def test_a_part_bought_on_site_is_recorded_with_its_receipt_and_priced_in(fault):
    """The technician buys a part in the market: it goes on the job with the
    receipt, the amount, what it was and a photo, and into the visit's cost."""
    from apps.maintenance.models import MaintenanceCostLine, MaintenancePurchase

    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(
        f"/api/maintenance/schedules/{job.id}/assign/",
        {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json",
    )
    visit = job.visits.get()
    def body():
        return {"visit": str(visit.id), "description": "5V 40A power supply, Meanwell", "quantity": 2,
                "amount": "3400", "shop": "Hall Road", "receipt": _upload("receipt.png", "rcpt"),
                "photo": _upload("psu.png", "psu")}

    # No receipt, no record.
    bare = body(); bare.pop("receipt")
    assert _client(tech).post("/api/maintenance/purchases/", bare, format="multipart").status_code == 400
    # Somebody else's visit is not theirs to spend on.
    stranger = User.objects.create_user(username="cm-stranger", password="x", role="technician")
    assert _client(stranger).post("/api/maintenance/purchases/", body(), format="multipart").status_code == 403
    r = _client(tech).post("/api/maintenance/purchases/", body(), format="multipart")
    assert r.status_code == 201, r.content
    assert r.data["bought_by_name"] and r.data["receipt"] and r.data["photo"]

    # The visit's other costs: getting there needs no part and no photo.
    r = _client(tech).post("/api/maintenance/purchases/", {
        "visit": str(visit.id), "kind": "travel", "description": "Fuel to site and back", "quantity": 1, "amount": "1500",
    }, format="multipart")
    assert r.status_code == 201, r.content
    assert r.data["kind_display"] == "Travel & fuel"

    seen = _client(office).get(f"/api/maintenance/visits/{visit.id}/").data
    assert [p["description"] for p in seen["purchases"]] == ["5V 40A power supply, Meanwell", "Fuel to site and back"]
    log = _client(office).get(f"/api/maintenance/schedules/{job.id}/activity/").data
    assert any(row["action"] == "purchase" and "3,400.00" in row["text"] for row in log)

    # Through to acceptance: the purchase is a cost line of its own.
    photos = f"/api/maintenance/visits/{visit.id}/photos/"
    _client(tech).post(photos, {"kind": "before", "image": _png()}, format="multipart")
    _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    _client(tech).post(photos, {"kind": "after", "image": _png("after"), "notes": "PSU replaced"}, format="multipart")
    assert _client(tech).post(f"/api/maintenance/visits/{visit.id}/complete/", {"resolved": True},
                              format="json").status_code == 200
    r = _client(office).post(f"/api/maintenance/visits/{visit.id}/review/", {"decision": "accepted"}, format="json")
    assert r.status_code == 200, r.content
    visit.refresh_from_db()
    lines = list(MaintenanceCostLine.objects.filter(record=visit.record))
    bought = [x for x in lines if x.source == MaintenanceCostLine.Source.PURCHASE]
    assert sorted(x.amount for x in bought) == [1500, 3400]
    assert any(x.description.startswith("Travel & fuel") for x in bought)
    assert visit.record.cost == sum(x.amount for x in lines)
    # And it is part of what the asset has cost.
    from apps.assets.costs import maintenance_cost

    assert maintenance_cost(job.device)["total"] >= 4900

    # Closed: what was bought stays on the record.
    gone = _client(tech).delete(f"/api/maintenance/purchases/{MaintenancePurchase.objects.first().pk}/")
    assert gone.status_code == 400, gone.content


@pytest.mark.django_db
def test_a_visit_worked_offline_keeps_the_times_it_happened(fault):
    """Photographed and started with no signal, uploaded hours later: the
    visit says when it started, and the history says it came in late."""
    from datetime import timedelta

    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(f"/api/maintenance/schedules/{job.id}/assign/",
                         {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json")
    visit = job.visits.get()
    then = timezone.now() - timedelta(hours=2)
    later = then + timedelta(minutes=5)
    r = _client(tech).post(f"/api/maintenance/visits/{visit.id}/photos/", {"kind": "before", "image": _png()},
                           format="multipart", HTTP_X_RECORDED_AT=then.isoformat(), HTTP_X_IDEMPOTENCY_KEY="op-photo-1")
    assert r.status_code == 201, r.content
    again = _client(tech).post(f"/api/maintenance/visits/{visit.id}/photos/", {"kind": "before", "image": _png("x")},
                               format="multipart", HTTP_X_RECORDED_AT=then.isoformat(), HTTP_X_IDEMPOTENCY_KEY="op-photo-1")
    assert again.status_code == 201 and visit.photos.count() == 1, "a resend adds no second photo"
    r = _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json",
                           HTTP_X_RECORDED_AT=later.isoformat(), HTTP_X_IDEMPOTENCY_KEY="op-start-1")
    assert r.status_code == 200, r.content
    visit.refresh_from_db()
    assert abs((visit.started_at - later).total_seconds()) < 1
    assert abs((visit.photos.get().taken_at - then).total_seconds()) < 1
    log = _client(office).get(f"/api/maintenance/schedules/{job.id}/activity/").data
    started = next(row for row in log if row["action"] == "started")
    assert "recorded offline" in started["text"]
    assert abs((timezone.datetime.fromisoformat(started["at"]) - later).total_seconds()) < 1


@pytest.mark.django_db
def test_a_job_born_with_the_assets_technician_lets_them_start(team, live_asset):
    """An asset with its own technician: the job opens on them, the ticket
    reads Assigned, and they can start on site. It used to read Open with a
    technician on it, and Open is not a state to start from."""
    live_asset.assigned_technician = team["tech"]
    live_asset.save(update_fields=["assigned_technician"])
    kind, _ = TicketIssueType.objects.get_or_create(name="CM Fault")
    r = _client(team["office"]).post("/api/tickets/", {
        "title": "Panel dark", "device": str(live_asset.id),
        "issue_type": str(kind.id), "category": "repair", "priority": "high",
    }, format="json")
    assert r.status_code == 201, r.content
    ticket = Ticket.objects.get(pk=r.data["id"])
    job = MaintenanceSchedule.objects.get(ticket=ticket)
    assert job.assigned_to == team["tech"]
    assert ticket.status == Ticket.Status.ASSIGNED and ticket.assigned_to == team["tech"]
    assert ticket.comments.filter(new_status=Ticket.Status.ASSIGNED).exists()

    visit = job.visits.get()
    assert visit.assigned_to == team["tech"]
    tech = _client(team["tech"])
    tech.post(f"/api/maintenance/visits/{visit.id}/photos/", {"kind": "before", "image": _png()}, format="multipart")
    r = tech.post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    assert r.status_code == 200, r.content
    ticket.refresh_from_db()
    assert ticket.status == Ticket.Status.IN_PROGRESS


@pytest.mark.django_db
def test_handing_the_visit_to_somebody_assigns_the_ticket_too(fault):
    """The office gives the open visit a technician by editing it, not
    through Assign: the ticket follows the job to Assigned all the same."""
    visit = fault["job"].visits.get()
    r = _client(fault["office"]).patch(
        f"/api/maintenance/visits/{visit.id}/", {"assigned_to": str(fault["tech"].id)}, format="json",
    )
    assert r.status_code == 200, r.content
    fault["ticket"].refresh_from_db()
    assert fault["ticket"].status == Ticket.Status.ASSIGNED
    assert fault["ticket"].assigned_to == fault["tech"]


@pytest.mark.django_db
def test_a_visit_held_while_its_ticket_reads_open_can_still_be_started(fault):
    """Old data: the technician holds the visit, the job has nobody and the
    ticket reads Open. Start puts the job and ticket on them and goes ahead."""
    job, tech = fault["job"], fault["tech"]
    visit = job.visits.get()
    MaintenanceSchedule.objects.filter(pk=job.pk).update(assigned_to=None)
    MaintenanceVisit.objects.filter(pk=visit.pk).update(assigned_to=tech)
    Ticket.objects.filter(pk=fault["ticket"].pk).update(status=Ticket.Status.OPEN, assigned_to=None)

    c = _client(tech)
    c.post(f"/api/maintenance/visits/{visit.id}/photos/", {"kind": "before", "image": _png()}, format="multipart")
    r = c.post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    assert r.status_code == 200, r.content
    job.refresh_from_db()
    fault["ticket"].refresh_from_db()
    assert job.assigned_to == tech
    assert fault["ticket"].status == Ticket.Status.IN_PROGRESS and fault["ticket"].assigned_to == tech


def _stamp(model, when, **kw):
    """A row dated in the past, as the phone would have sent it then."""
    row = model.objects.create(**kw)
    field = "at" if hasattr(row, "at") else "created_at"
    model.objects.filter(pk=row.pk).update(**{field: when})
    return row


@pytest.mark.django_db
def test_labour_is_priced_from_time_on_site_with_a_forgotten_check_out_reckoned(fault):
    """Work started at 09:00 on day 1 and was never paused; back on day 2
    and done at 11:30. Day 1 ends at the last work done that day, day 2
    starts at the first, and the reviewer prices those hours at their rate."""
    from datetime import datetime, timedelta
    from decimal import Decimal

    from apps.attendance.models import AttendanceRecord
    from apps.maintenance.models import MaintenanceActivity
    from apps.sites.models import Site

    visit = _to_review(fault)
    job, tech = fault["job"], fault["tech"]
    site = Site.objects.create(name="Labour Mall")
    MaintenanceSchedule.objects.filter(pk=job.pk).update(site=site)
    day1 = timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=10), datetime.min.time()))
    at = lambda d, h, m=0: day1 + timedelta(days=d, hours=h, minutes=m)  # noqa: E731
    MaintenanceVisit.objects.filter(pk=visit.pk).update(
        asset_verified_at=at(0, 9), started_at=at(0, 9), completed_at=at(1, 11, 30))
    _stamp(AttendanceRecord, at(0, 9), user=tech, site=site, check_type="check_in")
    for when in (at(0, 12, 30), at(1, 10), at(1, 11, 30)):
        _stamp(MaintenanceActivity, when, schedule=job, visit=visit, action="photo", text="x", actor=tech)
    _stamp(AttendanceRecord, at(1, 12), user=tech, site=site, check_type="check_out")

    r = _client(fault["office"]).get(f"/api/maintenance/visits/{visit.id}/")
    spent = r.data["time_on_site"]
    assert spent["hours"] == 5.0 and spent["reckoned"], spent  # 09:00-12:30, then 10:00-11:30
    assert [s["reckoned"] for s in spent["people"][0]["spells"]] == [True, True]

    r = _client(fault["office"]).post(f"/api/maintenance/visits/{visit.id}/review/", {
        "decision": "accepted", "labour": {"rate": "1000"},
    }, format="json")
    assert r.status_code == 200, r.content
    work = [line for line in r.data["cost_lines"] if line["source"] == "labour"]
    assert len(work) == 1 and Decimal(work[0]["amount"]) == Decimal("5000.00"), r.data["cost_lines"]
    visit.refresh_from_db()
    assert visit.record.cost == Decimal("5000.00")


@pytest.mark.django_db
def test_a_check_in_and_time_in_left_open_close_at_that_days_last_work(team):
    from datetime import datetime, timedelta
    from decimal import Decimal

    from apps.attendance.models import AttendanceRecord, DutyRecord
    from apps.attendance.tasks import close_forgotten_days
    from apps.sites.models import Site

    tech = team["tech"]
    site = Site.objects.create(name="Forgot Mall")
    day = timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=1), datetime.min.time()))
    _stamp(DutyRecord, day + timedelta(hours=8), user=tech, kind="time_in")
    _stamp(AttendanceRecord, day + timedelta(hours=9), user=tech, site=site, check_type="check_in")
    _stamp(AttendanceRecord, day + timedelta(hours=15), user=tech, site=site, check_type="check_in")

    assert close_forgotten_days() == 2
    out = AttendanceRecord.objects.filter(user=tech).order_by("-created_at").first()
    assert out.check_type == "check_out" and out.created_at == day + timedelta(hours=15, seconds=1)
    off = DutyRecord.objects.filter(user=tech).order_by("-at").first()
    assert off.kind == "time_out" and off.automatic and off.at == day + timedelta(hours=15, seconds=1)
    assert close_forgotten_days() == 0  # nothing left open


@pytest.mark.django_db
def test_an_unresolved_visit_still_records_what_it_cost(fault):
    """Not fixed, but the trip was made: its man-hours are recorded on a
    partial record and count in what the asset has cost."""
    from decimal import Decimal

    from apps.assets.costs import maintenance_cost
    from apps.maintenance.models import MaintenanceRecord

    visit = _to_review(fault)
    r = _client(fault["office"]).post(f"/api/maintenance/visits/{visit.id}/review/", {
        "decision": "unresolved", "reason": "Board still dead", "technician": str(fault["tech"].id),
        "next_due": str(timezone.localdate()), "labour": {"hours": "2", "rate": "500"},
    }, format="json")
    assert r.status_code == 200, r.content
    visit.refresh_from_db()
    assert visit.record.status == MaintenanceRecord.Status.PARTIAL
    assert visit.record.cost == Decimal("1000.00")
    assert maintenance_cost(fault["job"].device)["total"] == Decimal("1000.00")


@pytest.mark.django_db
def test_a_reviewed_visit_can_be_priced_afterwards(fault):
    """Reviewed before its cost was asked for: the office records it later,
    man-hours included; nobody else may, and an unreviewed visit is not priced."""
    from decimal import Decimal

    from apps.maintenance.models import MaintenanceRecord

    visit = _to_review(fault)
    url = f"/api/maintenance/visits/{visit.id}/price/"
    assert _client(fault["office"]).post(url, {}, format="json").status_code == 400  # not reviewed yet
    MaintenanceVisit.objects.filter(pk=visit.pk).update(review_decision="unresolved", status="completed")
    body = {"labour": {"hours": "1.5", "rate": "1000"}, "cost_lines": [{"description": "Ladder hire", "amount": "500"}]}
    assert _client(fault["tech"]).post(url, body, format="json").status_code == 403
    r = _client(fault["office"]).post(url, body, format="json")
    assert r.status_code == 200, r.content
    visit.refresh_from_db()
    assert visit.record.status == MaintenanceRecord.Status.PARTIAL
    assert visit.record.cost == Decimal("2000.00")


@pytest.mark.django_db
def test_the_technician_hears_a_part_answer_even_when_the_office_asked(fault):
    """The office asks for a part on the technician's job; when it is
    approved, the technician is told, not only the person who asked."""
    from apps.assets.models import MaterialType
    from apps.inventory.models import InventoryItem
    from apps.notifications.models import Notification

    job, tech, office = fault["job"], fault["tech"], fault["office"]
    _client(office).post(f"/api/maintenance/schedules/{job.id}/assign/",
                         {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json")
    item = InventoryItem.objects.create(material_type=MaterialType.objects.get_or_create(name="CM Cable", unit="meter")[0], quantity=10)
    asked = _client(office).post("/api/maintenance/part-requests/", {
        "schedule": str(job.id), "quantity_requested": 1, "name": "Spare", "item": str(item.pk),
    }, format="json")
    assert asked.status_code == 201, asked.content
    boss = User.objects.create_superuser(username="cm-boss", password="x")
    r = _client(boss).post(f"/api/maintenance/part-requests/{asked.data['id']}/decide/", {"approve": True, "quantity": 1}, format="json")
    assert r.status_code == 200, r.content
    assert Notification.objects.filter(recipient=tech, notification_type="request_answered").exists()


def _started(fault):
    """Assigned, photographed and started by the technician."""
    job, tech = fault["job"], fault["tech"]
    _client(fault["office"]).post(f"/api/maintenance/schedules/{job.id}/assign/",
                                  {"technician": str(tech.id), "due_date": str(timezone.localdate())}, format="json")
    visit = job.visits.order_by("-sequence").first()
    _client(tech).post(f"/api/maintenance/visits/{visit.id}/photos/", {"kind": "before", "image": _png()}, format="multipart")
    r = _client(tech).post(f"/api/maintenance/visits/{visit.id}/start/", {}, format="json")
    assert r.status_code == 200, r.content
    return visit


@pytest.mark.django_db
def test_the_technician_pauses_and_resumes_and_only_they_may(fault):
    visit, tech = _started(fault), fault["tech"]
    url = f"/api/maintenance/visits/{visit.id}"
    assert _client(fault["other"]).post(f"{url}/pause/", {}, format="json").status_code == 403
    r = _client(tech).post(f"{url}/pause/", {"reason": "Shop closed, back tomorrow"}, format="json")
    assert r.status_code == 200 and r.data["paused_since"], r.content
    assert _client(tech).post(f"{url}/pause/", {}, format="json").status_code == 400  # already paused
    job = _client(tech).get(f"/api/maintenance/schedules/{fault['job'].id}/").data
    assert "resume" in job["allowed_actions"] and "pause" not in job["allowed_actions"]
    r = _client(tech).post(f"{url}/resume/", {}, format="json")
    assert r.status_code == 200 and r.data["paused_since"] is None, r.content
    assert len(r.data["pauses"]) == 1


@pytest.mark.django_db
def test_man_hours_leave_out_the_paused_night(fault):
    """Started 09:00, paused 12:00, resumed 09:00 next day, done 11:00:
    five hours of work, not twenty-six."""
    from datetime import datetime, timedelta

    from apps.maintenance import lifecycle
    from apps.sites.models import Site

    visit, tech = _started(fault), fault["tech"]
    MaintenanceSchedule.objects.filter(pk=fault["job"].pk).update(site=Site.objects.create(name="Pause Mall"))
    d = timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=5), datetime.min.time()))
    MaintenanceVisit.objects.filter(pk=visit.pk).update(started_at=d + timedelta(hours=9))
    visit.refresh_from_db()
    lifecycle.pause(visit, user=tech, at=d + timedelta(hours=12))
    lifecycle.resume(visit, user=tech, at=d + timedelta(days=1, hours=9))
    MaintenanceVisit.objects.filter(pk=visit.pk).update(completed_at=d + timedelta(days=1, hours=11))
    visit.refresh_from_db()
    spent = lifecycle.time_on_site(visit)
    assert spent["people"][0]["hours"] == 5.0, spent
    assert not spent["reckoned"]


@pytest.mark.django_db
def test_checking_out_with_work_going_pauses_it(fault):
    visit, tech = _started(fault), fault["tech"]
    r = _client(tech).post("/api/attendance/records/", {"check_type": "check_out"}, format="json")
    assert r.status_code == 201, r.content
    visit.refresh_from_db()
    pause = visit.pauses.get()
    assert pause.automatic and pause.resumed_at is None


@pytest.mark.django_db
def test_paused_and_checked_out_the_work_waits_for_the_next_check_in(fault, settings):
    """Paused, checked out: nobody resumes it - not the technician, not an
    administrator on the web - until the technician checks in again. The
    visit lists both stays at the site."""
    from apps.accounts.models import User
    from apps.attendance.models import AttendanceRecord
    from apps.sites.models import Site

    job, tech = fault["job"], fault["tech"]
    here = Site.objects.create(name="Mall atrium", address="x")
    job.site = here
    job.save(update_fields=["site"])
    AttendanceRecord.objects.create(user=tech, check_type="check_in", site=here)
    visit = _started(fault)
    settings.FIELD_WORK_NEEDS_CHECK_IN = True
    url = f"/api/maintenance/visits/{visit.id}"
    admin = User.objects.create_superuser(username="cm-admin", password="x")

    assert _client(tech).post(f"{url}/pause/", {"reason": "Lunch"}, format="json").status_code == 200
    AttendanceRecord.objects.create(user=tech, check_type="check_out", site=here)
    gone = _client(admin).post(f"{url}/resume/", {}, format="json")
    assert gone.status_code == 403 and "is not checked in at Mall atrium" in str(gone.data["detail"]), gone.content
    assert _client(tech).post(f"{url}/resume/", {}, format="json").status_code == 403
    job_data = _client(admin).get(f"/api/maintenance/schedules/{job.id}/").data
    assert "resume" not in job_data["allowed_actions"], job_data["allowed_actions"]
    assert _client(tech).get(f"{url}/").data["technician_here"] is False

    AttendanceRecord.objects.create(user=tech, check_type="check_in", site=here)
    assert "resume" in _client(admin).get(f"/api/maintenance/schedules/{job.id}/").data["allowed_actions"]
    r = _client(tech).post(f"{url}/resume/", {}, format="json")
    assert r.status_code == 200 and r.data["technician_here"] is True, r.content
    stays = r.data["on_site"]["stays"]
    assert len(stays) == 2 and stays[0]["checked_out_at"] and stays[1]["checked_out_at"] is None, stays


@pytest.mark.django_db
def test_a_helpers_hours_are_their_check_ins_while_the_work_ran_priced_at_their_own_rate(fault):
    """Work 09:00-12:00, paused overnight, 09:00-11:00 next day. The helper
    was checked in 08:00-13:00 and 08:30-10:00: 3 h + 1 h of that was work.
    Each is priced at their own rate, as their own line."""
    from datetime import datetime, timedelta

    from apps.accounts.models import User
    from apps.attendance.models import AttendanceRecord
    from apps.maintenance import lifecycle
    from apps.sites.models import Site

    visit, tech = _started(fault), fault["tech"]
    site = Site.objects.create(name="Helper Mall")
    MaintenanceSchedule.objects.filter(pk=fault["job"].pk).update(site=site)
    helper = User.objects.create_user(username="cm-helper", password="x", first_name="Hamid", role="technician")
    visit.helpers.add(helper)
    d = timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=5), datetime.min.time()))
    for kind, at in [("check_in", 8), ("check_out", 13), ("check_in", 24 + 8.5), ("check_out", 24 + 10)]:
        rec = AttendanceRecord.objects.create(user=helper, check_type=kind, site=site)
        AttendanceRecord.objects.filter(pk=rec.pk).update(created_at=d + timedelta(hours=at))
    MaintenanceVisit.objects.filter(pk=visit.pk).update(started_at=d + timedelta(hours=9))
    visit.refresh_from_db()
    lifecycle.pause(visit, user=tech, at=d + timedelta(hours=12))
    lifecycle.resume(visit, user=tech, at=d + timedelta(days=1, hours=9))
    MaintenanceVisit.objects.filter(pk=visit.pk).update(completed_at=d + timedelta(days=1, hours=11))
    visit.refresh_from_db()

    spent = {p["id"]: p for p in lifecycle.time_on_site(visit)["people"]}
    assert spent[str(tech.pk)]["hours"] == 5.0 and spent[str(helper.pk)]["hours"] == 4.0, spent

    record = lifecycle._file_record(visit.schedule, visit, tech)
    lifecycle.price_the_visit(record, visit, labour={"people": [
        {"id": str(tech.pk), "rate": "1000"}, {"id": str(helper.pk), "rate": "400"},
    ]})
    lines = sorted((l.description, l.amount) for l in record.cost_lines.filter(source="labour"))
    assert [a for _, a in lines] == [Decimal("1600.00"), Decimal("5000.00")], lines
    assert any("Hamid" in d for d, _ in lines), lines
