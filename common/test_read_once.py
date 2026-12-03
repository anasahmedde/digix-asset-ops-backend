"""Lists must not go back to the database for every row, and a save must
never be answered from memory (common/read_once.py)."""
from datetime import timedelta

import pytest
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from common.read_once import ReadOnceMiddleware, read_once


def test_the_memory_lasts_one_read_and_never_covers_a_save():
    calls = []

    @read_once(lambda key: key)
    def look_up(key):
        calls.append(key)
        return len(calls)

    def view(request):
        return HttpResponse(f"{look_up('a')} {look_up('a')} {look_up('b')} {look_up(None)} {look_up(None)}")

    handle, make = ReadOnceMiddleware(view), RequestFactory()
    assert handle(make.get("/")).content == b"1 1 2 3 4", "once per key; no key, no memory"
    assert handle(make.get("/")).content == b"5 5 6 7 8", "the next read starts empty"
    assert handle(make.post("/")).content == b"9 10 11 12 13", "a save always looks again"
    assert (look_up("a"), look_up("a")) == (14, 15), "and so does anything outside a request"


def _queries(client, url):
    client.get(url)  # whatever is read once per process
    with CaptureQueriesContext(connection) as seen:
        r = client.get(url)
    assert r.status_code == 200, r.content
    return len(seen), r.json()["results"]


@pytest.fixture
def office(db):
    from apps.accounts.models import User

    user = User.objects.create_user(username="ro-office", password="x", role="ops_manager")
    return APIClient(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")


@pytest.mark.django_db
def test_maintenance_list_costs_the_same_however_many_visits(office):
    from apps.accounts.models import User
    from apps.assets.models import AssetType, Device
    from apps.attendance.models import AttendanceRecord
    from apps.maintenance.models import (
        MaintenanceSchedule, MaintenanceVisit, MaintenanceVisitPause, MaintenanceVisitPhoto,
    )
    from apps.sites.models import Site

    tech = User.objects.create_user(username="ro-tech", password="x", role="technician")
    helper = User.objects.create_user(username="ro-help", password="x", role="technician")
    site, kind = Site.objects.create(name="RO Mall"), AssetType.objects.create(name="RO Screen")
    now = timezone.now()
    AttendanceRecord.objects.create(user=tech, site=site, check_type="check_in")

    def add(visits):
        n = Device.objects.count()
        job = MaintenanceSchedule.objects.create(
            title=f"Round {n}", device=Device.objects.create(asset_type=kind, asset_code=f"RO-{n}", status="active"),
            site=site, assigned_to=tech, next_due=timezone.localdate(), start_date=timezone.localdate(),
        )
        MaintenanceVisit.objects.filter(schedule=job).delete()
        for i in range(visits):
            # Work that ran on for days: each day used to be looked up by itself.
            began = now - timedelta(days=9 - i)
            v = MaintenanceVisit.objects.create(
                schedule=job, sequence=i + 1, due_date=began.date(), assigned_to=tech, status="awaiting_review",
                asset_verified_at=began, started_at=began, completed_at=began + timedelta(days=4),
            )
            v.helpers.add(helper)
            MaintenanceVisitPause.objects.create(visit=v, paused_at=began + timedelta(hours=1), resumed_at=began + timedelta(hours=2))
            MaintenanceVisitPhoto.objects.create(visit=v, kind="before", image="x.png", taken_by=tech)

    add(1)
    small, _ = _queries(office, "/api/maintenance/schedules/?page_size=1000")
    add(4), add(4), add(4)
    large, rows = _queries(office, "/api/maintenance/schedules/?page_size=1000")
    assert [len(r["visits"]) for r in rows].count(4) == 3 and rows[0]["visits"][0]["has_before_photo"] is True
    assert rows[0]["visits"][0]["helper_names"] == ["ro-help"]
    assert large <= small + 2, f"{small} queries for 1 visit, {large} for 13"


@pytest.mark.django_db
def test_purchase_order_list_costs_the_same_however_many_lines(office):
    from apps.assets.models import AssetComponent, AssetType, Device
    from apps.inventory.models import InventoryItem
    from apps.assets.models import MaterialType
    from apps.procurement.models import PurchaseOrder, PurchaseOrderItem
    from apps.suppliers.models import Supplier
    from apps.teams.models import Project, ProjectScopeItem

    supplier, kind = Supplier.objects.create(name="RO Supply"), AssetType.objects.create(name="RO Stand")

    def add(lines):
        po = PurchaseOrder.objects.create(supplier=supplier, expected_delivery=timezone.localdate())
        for _ in range(lines):
            n = Device.objects.count()
            asset = Device.objects.create(asset_type=kind, asset_code=f"RP-{n}")
            ProjectScopeItem.objects.create(project=Project.objects.create(name=f"RO Project {n}"), device=asset)
            stock = InventoryItem.objects.create(material_type=MaterialType.objects.create(name=f"RO Cable {n}", unit="meter"), sku=f"RO-{n}")
            line = PurchaseOrderItem.objects.create(purchase_order=po, description="Cable", quantity=1, unit_price=5, inventory_item=stock)
            AssetComponent.objects.create(device=asset, name=f"Cable {n}", quantity=1, inventory_item=stock, purchase_order_item=line)
        return po

    add(1)
    small, _ = _queries(office, "/api/procurement/orders/?page_size=200")
    add(5), add(5)
    large, rows = _queries(office, "/api/procurement/orders/?page_size=200")
    assert rows[0]["raised_for"]["kind"] == "mixed" and len(rows[0]["items"]) == 5
    assert large <= small + 1, f"{small} queries for 1 line, {large} for 11"


@pytest.mark.django_db
def test_people_list_keeps_its_order_and_counts(office):
    from apps.accounts.models import User

    boss = User.objects.create_user(username="ro-boss", password="x", role="ops_manager")
    for i in range(3):
        User.objects.create_user(username=f"ro-{i}", password="x", role="technician", reports_to=boss)
    n, rows = _queries(office, "/api/accounts/users/?page_size=100")
    assert [r["id"] for r in rows] == [str(pk) for pk in User.objects.order_by("-date_joined").values_list("pk", flat=True)]
    assert next(r for r in rows if r["username"] == "ro-boss")["direct_report_count"] == 3
    assert n <= 10, n
