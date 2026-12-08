"""The DIGIX Suite link, against a fake Suite that keeps one job's stage."""

from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.assets.models import Device
from apps.clients.models import Client
from apps.finance.ledger import quotation_billing as suite_billing
from apps.finance.serializers import InvoiceSerializer
from apps.quotations import suite
from apps.quotations.models import Quotation
from apps.teams.models import BOMAllocation, Project, ProjectBOMLine

RID = "quote-1795245837570-nfvhxl"


def _row(stage):
    return {
        "id": RID, "workflow": {"stage": stage, "label": stage.replace("_", " ").title()},
        "operations": {"execution": {
            "joNumber": "JO-001", "poNumber": "PO-UNI-001", "poAmount": 542800, "frozenVersion": 1,
            "targetClosingDate": "2026-12-05", "quotationNet": 460000, "quotationGstPct": 18, "quotationGrand": 542800,
            "frozenRevisionSnapshot": {"data": {
                "quotation": {"number": "DIGIX 2026 001", "client": "Unilever", "project": "DMC NSO Axe Category",
                              "location": "Dolmen Mall Clifton, Karachi", "gstPct": 18, "discount": 0},
                "products": [
                    {"title": "P2.5 Indoor LED / SMD Screen", "areaSqft": 60, "qty": 2, "rate": 1500},
                    {"title": "55 inch Android Signage Display", "custom": True, "qty": 3, "rate": 85000},
                ],
                "additionalItems": [
                    {"name": "Installation & Commissioning", "selected": True, "qty": 1, "rate": 25000},
                    {"name": "Steel Structure", "selected": False, "qty": 1, "rate": 40000},
                ],
            }},
        }},
    }


class FakeSuite:
    def __init__(self, stage="production_go_ahead"):
        self.stage, self.calls, self.refuse = stage, [], None

    def __call__(self, channel, arg=None):
        self.calls.append((channel, arg))
        if self.refuse and channel == self.refuse:
            raise suite.SuiteError("Assign a Primary Job Owner before requesting completion.")
        if channel == "operations:list":
            return {"rows": [_row(self.stage)]}
        if channel == "operations:get-quotation":
            return {"row": _row(self.stage)}
        if channel == "operations:acknowledge-go-ahead":
            assert self.stage == "production_go_ahead"
            self.stage = "execution"
        elif channel == "operations:complete":
            assert self.stage == "execution"
            self.stage = "sales_verification"
        return {"ok": True}

    def channels(self):
        return [c for c, _ in self.calls]


@pytest.fixture
def fake(settings, monkeypatch):
    settings.SUITE_URL = "http://suite.test"
    f = FakeSuite()
    monkeypatch.setattr(suite, "call", f)
    return f


@pytest.fixture
def api(db):
    c = APIClient()
    c.force_authenticate(User.objects.create_user(username="st-mkt", password="x", role="marketing"))
    return c


@pytest.fixture
def unilever(db):
    return Client.objects.create(name="Unilever Pakistan")


@pytest.mark.django_db
def test_suite_go_ahead_makes_quotation_project_and_one_asset_per_product_unit(fake, api, unilever):
    listed = api.get("/api/quotations/quotations/suite/").json()
    assert listed["enabled"] is True
    job = listed["jobs"][0]
    assert (job["job_number"], job["client"], job["stage"], job["linked"]) == ("JO-001", "Unilever", "production_go_ahead", None)
    assert [(x["title"], x["qty"], x["asset"]) for x in job["lines"]] == [
        ("P2.5 Indoor LED / SMD Screen", 2, True), ("55 inch Android Signage Display", 3, True),
        ("Installation & Commissioning", 1, False),  # a line not selected in Suite is not billed
    ]

    r = api.post("/api/quotations/quotations/suite/create-project/", {"record_id": RID, "client": str(unilever.pk)}, format="json")
    assert r.status_code == 201, r.content
    assert r.data["assets"] == 5 and r.data["suite_sync_error"] == ""

    q = Quotation.objects.get(suite_record_id=RID)
    assert q.quote_number == "DIGIX 2026 001"  # the same number as in Suite
    assert (q.status, q.client, q.suite_client_name, q.suite_job_number) == ("accepted", unilever, "Unilever", "JO-001")
    # The value includes Suite's GST, as a line of its own, and so matches the client's PO.
    assert q.total_amount == Decimal("542800.00") and q.tax_included
    assert q.items.get(description="GST 18% (Suite)").unit_price == Decimal("82800.00")
    assert q.client_po_number == "PO-UNI-001" and q.client_po_amount == Decimal("542800.00")
    # No invoice yet: the full one waits until Sales closes the job in Suite (8-Dec-2026); advances may come first.
    assert not q.invoices.exists()
    billing = suite_billing(q)
    assert (billing["quoted"], billing["po_left"], billing["tax_included"], billing["final_open"]) == (
        Decimal("542800.00"), Decimal("542800.00"), True, False)
    from apps.finance.ledger import final_invoice_refusal
    assert final_invoice_refusal(q, Decimal("542800.00")) and final_invoice_refusal(q, Decimal("100000")) is None
    assert not ProjectBOMLine.objects.filter(description__startswith="GST").exists()  # not something to build

    project = Project.objects.get(source_quotation=q)
    assert (project.name, project.client, str(project.target_date)) == ("Project: DMC NSO Axe Category", unilever, "2026-12-05")
    screen = ProjectBOMLine.objects.get(project=project, description="P2.5 Indoor LED / SMD Screen")
    assert (screen.quantity, screen.unit_price) == (2, Decimal("90000.00"))  # 60 sq ft x 1500
    assert Device.objects.filter(project=project).count() == 5
    assert BOMAllocation.objects.filter(bom_line=screen, device__isnull=False).count() == 2
    assert not BOMAllocation.objects.filter(bom_line__description="Installation & Commissioning").exists()

    # Making the project here acknowledged the Go-Ahead in Suite.
    assert fake.stage == "execution" and q.suite_acknowledged_at is not None
    again = api.get("/api/quotations/quotations/suite/").json()["jobs"][0]
    assert again["linked"]["project"] == str(project.pk)
    # One project per Suite job.
    dup = api.post("/api/quotations/quotations/suite/create-project/", {"record_id": RID, "client": str(unilever.pk)}, format="json")
    assert dup.status_code == 400


@pytest.mark.django_db
def test_completed_project_sends_suite_job_to_sales_check_and_a_refusal_can_be_retried(
        fake, api, unilever, django_capture_on_commit_callbacks):
    api.post("/api/quotations/quotations/suite/create-project/", {"record_id": RID, "client": str(unilever.pk)}, format="json")
    q = Quotation.objects.get(suite_record_id=RID)
    project = Project.objects.get(source_quotation=q)

    fake.refuse = "operations:complete"
    with django_capture_on_commit_callbacks(execute=True):
        project.status = Project.Status.COMPLETED
        project.save(update_fields=["status", "updated_at"])
    q.refresh_from_db()
    assert fake.stage == "execution" and q.suite_completed_at is None
    assert "Primary Job Owner" in q.suite_sync_error  # kept to show, and to retry

    fake.refuse = None
    r = api.post(f"/api/quotations/quotations/{q.pk}/suite-sync/")
    assert r.status_code == 200, r.content
    assert r.data["suite_sync_error"] == "" and r.data["suite_completed_at"]
    assert fake.stage == "sales_verification"
    done = [a for c, a in fake.calls if c == "operations:complete"][-1]
    assert done["referJvcToSales"] is True and done["id"] == RID


@pytest.mark.django_db
def test_suite_link_refuses_bad_input_and_closed_jobs(fake, api, unilever):
    url = "/api/quotations/quotations/suite/create-project/"
    assert api.post(url, {"record_id": RID, "client": "not-a-uuid"}, format="json").status_code == 400
    fake.stage = "closed"
    r = api.post(url, {"record_id": RID, "client": str(unilever.pk)}, format="json")
    assert r.status_code == 400 and "Production Go-Ahead" in r.data["detail"]
    assert api.get("/api/quotations/quotations/suite/").json()["jobs"] == []  # a closed job nobody linked is not offered
    assert not Quotation.objects.exists()


@pytest.mark.django_db
def test_suite_link_off_without_an_address(api):
    assert api.get("/api/quotations/quotations/suite/").json() == {"enabled": False, "jobs": []}


@pytest.mark.django_db
def test_suite_sign_in_is_only_for_people_given_the_right(settings):
    import jwt

    from apps.accounts.models import UserCapability
    from apps.accounts.roles import defaults_for

    settings.SUITE_SSO_SECRET = "s" * 40
    # Nobody but the Super Admin holds it until it is ticked on Roles & Rights.
    assert "use_suite" in defaults_for("super_admin")
    assert not any("use_suite" in defaults_for(r) for r in ("group_head", "ops_manager", "marketing_head", "marketing"))

    person = User.objects.create_user(username="st-sso", password="x", role="marketing", email="Sana@Digix.PK",
                                      first_name="Sana", last_name="Khan")
    c = APIClient()
    c.force_authenticate(person)
    url = "/api/quotations/quotations/suite/sign-in/"
    assert c.get(url).status_code == 403

    UserCapability.objects.create(user=person, capability="use_suite", allowed=True)
    r = c.get(url)
    assert r.status_code == 200, r.content
    claims = jwt.decode(r.data["token"], settings.SUITE_SSO_SECRET, algorithms=["HS256"], audience="digix-suite")
    assert (claims["email"], claims["name"], claims["iss"]) == ("sana@digix.pk", "Sana Khan", "digix-asset-ops")
    assert claims["exp"] - claims["iat"] == 60
    assert c.get(url).data["token"] != r.data["token"]  # a fresh one each time

    person.email = ""
    person.save(update_fields=["email"])
    assert c.get(url).status_code == 400


@pytest.mark.django_db
def test_no_tax_goes_on_top_of_a_suite_value_that_includes_gst(fake, api, unilever):
    api.post("/api/quotations/quotations/suite/create-project/", {"record_id": RID, "client": str(unilever.pk)}, format="json")
    q = Quotation.objects.get(suite_record_id=RID)
    q.invoices.all().delete()
    data = {"quotation": str(q.pk), "description": "Advance", "amount": "100000", "tax_amount": "18000",
            "issue_date": "2026-11-23", "due_date": "2026-12-23"}
    s = InvoiceSerializer(data=data)
    assert not s.is_valid() and "already includes GST" in str(s.errors["tax_amount"])
    assert InvoiceSerializer(data={**data, "tax_amount": "0"}).is_valid()


@pytest.mark.django_db
def test_a_suite_quotation_made_before_gets_its_gst_and_its_draft_follows(unilever):
    import importlib

    from django.apps import apps

    from apps.finance.ledger import draft_full_invoice

    q = Quotation.objects.create(title="JO-001", client=unilever, status="accepted", suite_record_id=RID,
                                 notes="Suite GST 18% (gross 236000.00) is not in the lines; set the tax on the invoice.")
    q.items.create(description="P3 Outdoor screen", quantity=1, unit_price=Decimal("200000.00"))
    q.recalc_total()
    draft_full_invoice(q)
    importlib.import_module("apps.quotations.migrations.0004_suite_value_includes_gst").add_gst(apps, None)
    q.refresh_from_db()
    assert (q.total_amount, q.notes) == (Decimal("236000.00"), "")
    assert q.items.get(description="GST 18% (Suite)").unit_price == Decimal("36000.00")
    inv = q.invoices.get()
    assert (inv.amount, inv.total_amount, inv.description) == (Decimal("236000.00"), Decimal("236000.00"), "Full quotation value incl. GST")


@pytest.mark.django_db
def test_suite_lets_in_only_people_given_the_right_here(settings):
    import time

    import jwt

    from apps.accounts.models import UserCapability

    settings.SUITE_SSO_SECRET, settings.SUITE_EMAIL = "s" * 40, "asset-link@digix.com"

    def ask(email, secret=settings.SUITE_SSO_SECRET):
        now = int(time.time())
        token = jwt.encode({"iss": "digix-suite", "aud": "digix-asset-ops", "email": email, "iat": now, "exp": now + 60},
                           secret, algorithm="HS256")
        return APIClient().post("/api/auth/suite-access/", HTTP_AUTHORIZATION=f"Bearer {token}")

    person = User.objects.create_user(username="hamza.rasheed@adsells.biz", email="hamza.rasheed@adsells.biz",
                                      password="x", role="marketing")
    assert ask("hamza.rasheed@adsells.biz", secret="x" * 40).status_code == 403  # only Suite may ask
    assert ask("Hamza.Rasheed@adsells.biz").data == {"allowed": False}
    UserCapability.objects.create(user=person, capability="use_suite", allowed=True)
    assert ask("Hamza.Rasheed@adsells.biz").data == {"allowed": True}
    assert ask("asset-link@digix.com").data == {"allowed": True}  # the link's own account
    assert ask("someone@else.com").data == {"allowed": False}
    person.is_active = False
    person.save(update_fields=["is_active"])
    assert ask("hamza.rasheed@adsells.biz").data == {"allowed": False}


@pytest.mark.django_db
def test_suite_checks_passwords_here_so_a_reset_here_works_in_suite(settings):
    import time

    import jwt

    from apps.accounts.models import UserCapability

    settings.SUITE_SSO_SECRET, settings.SUITE_EMAIL = "s" * 40, "asset-link@digix.com"

    def ask(email, password):
        now = int(time.time())
        token = jwt.encode({"iss": "digix-suite", "aud": "digix-asset-ops", "email": email, "iat": now, "exp": now + 60},
                           settings.SUITE_SSO_SECRET, algorithm="HS256")
        return APIClient().post("/api/auth/suite-access/", {"password": password}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {token}").data

    person = User.objects.create_user(username="m.waseem@adsells.biz", email="m.waseem@adsells.biz",
                                      password="Old-pass-1", role="supervisor")
    UserCapability.objects.create(user=person, capability="use_suite", allowed=True)
    assert ask("M.Waseem@adsells.biz", "Old-pass-1") == {"allowed": True, "known": True, "password_ok": True}
    person.set_password("New-pass-2")  # an administrator resets it in Teams
    person.save()
    assert ask("m.waseem@adsells.biz", "Old-pass-1") == {"allowed": True, "known": True, "password_ok": False}
    assert ask("m.waseem@adsells.biz", "New-pass-2")["password_ok"] is True
    # Not a person here (the link's own account): Suite keeps its own password check.
    assert ask("asset-link@digix.com", "whatever") == {"allowed": True, "known": False, "password_ok": None}


@pytest.mark.django_db
def test_suite_size_fills_the_asset_register():
    from apps.quotations.suite import _size

    assert _size({"dimensions": "12.60 × 7.87 ft"}) == {
        "dimension_unit": "ft", "length_in": Decimal("12.60"), "width_in": Decimal("7.87")}
    assert _size({"dimensions": "A 3.00 ft + B 2.00 ft × H 2.50 ft"})["length_in"] == Decimal("5.00")
    assert _size({"title": "Digital Standees — 55 inches", "catalogueSnapshot": {"variantName": "55 inches"}}) == {
        "diagonal_inches": Decimal("55")}
    assert _size({"title": "Custom Product"}) == {}


@pytest.mark.django_db
def test_suite_project_waits_for_sales_then_completes_when_suite_closes_it(fake, api, unilever, django_capture_on_commit_callbacks):
    from apps.notifications.models import Notification
    from apps.quotations.tasks import sync_suite_jobs

    manager = User.objects.create_user(username="st-pm", password="x", role="ops_manager")
    api.post("/api/quotations/quotations/suite/create-project/", {"record_id": RID, "client": str(unilever.pk)}, format="json")
    q = Quotation.objects.get(suite_record_id=RID)
    project = Project.objects.get(source_quotation=q)
    project.manager = manager
    project.save(update_fields=["manager"])
    assert project.start_date is not None  # the day it was created here

    before = Notification.objects.filter(recipient=manager).count()
    sync_suite_jobs()  # first read only learns where the job stands
    assert Notification.objects.filter(recipient=manager).count() == before

    # The work is done: Sales checks it in Suite before it is Completed.
    assert project.awaits_sales_check()
    with django_capture_on_commit_callbacks(execute=True):
        project.status = Project.Status.SALES_CHECK
        project.save(update_fields=["status", "updated_at"])
    assert fake.stage == "sales_verification"

    fake.stage = "closed"  # Sales signs it off in Suite
    sync_suite_jobs()
    project.refresh_from_db(); q.refresh_from_db()
    assert project.status == Project.Status.COMPLETED and q.suite_closed_at is not None
    # Invoicing in full opens: Finance finds the draft for the whole value, GST in it.
    inv = q.invoices.get()
    assert (inv.amount, inv.tax_amount, inv.total_amount) == (q.total_amount, 0, q.total_amount)
    assert inv.description == "Full quotation value incl. GST" and suite_billing(q)["final_open"]
    note = Notification.objects.get(recipient=manager, title__startswith="Sales approved")
    assert note.link == f"/projects?project={project.pk}"


@pytest.mark.django_db
def test_a_quotation_approved_in_suite_is_told_here(fake, unilever):
    from apps.notifications.models import Notification
    from apps.quotations.models import SuiteJobStage
    from apps.quotations.tasks import sync_suite_jobs

    pm = User.objects.create_user(username="st-ops", password="x", role="super_admin")
    SuiteJobStage.objects.create(record_id="some-older-job", stage="closed")  # not the first read
    sync_suite_jobs()
    note = Notification.objects.get(recipient=pm)
    assert note.title == "Quotation approved in Suite: DIGIX 2026 001" and note.link == "/quotations?view=suite"
    sync_suite_jobs()  # told once
    assert Notification.objects.filter(recipient=pm).count() == 1
