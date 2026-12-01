"""QA tests: E3 Blood management, blood units.

Stories:  #17 Blood unit registration · #18 Blood collection and testing status · #19 Expiry alerts and stock
API:      GET  /api/blood/units/?status=&group=&component=   units at the user's hospital
          POST /api/blood/units/                             register a unit
          GET  /api/blood/units/<id>/                        a unit with its screening results
          POST /api/blood/units/<id>/tests/                  {"test": "hiv", "passed": true} record a result
          POST /api/blood/units/<id>/actions/                {"action": "release"} change its status
          GET  /api/blood/stock/?nearExpiryDays=3            stock per group and component

Lifecycle: a new unit is quarantined -> all 5 screening tests pass -> available (or one fails -> discarded).
Each test is one test case (TC-BLD-xx): story, acceptance criterion, Given / When / Then.
"""

from datetime import timedelta

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.blood.models import REQUIRED_TESTS, BloodUnit, UnitStatus
from apps.core import clock
from qa_support import audit_actions, blood_unit, client, client_as, hospital, reload

pytestmark = pytest.mark.django_db

UNITS = reverse("blood-units")
STOCK = reverse("blood-stock")


def register(api, **fields):
    collected = clock.now() - timedelta(hours=2)
    data = {
        "id": "DIN-0001",
        "group": "O-",
        "component": "redCells",
        "collectedAt": collected.isoformat(),
        "location": "Blood fridge 1",
    }
    return api.post(UNITS, {**data, **fields}, format="json")


def record_test(api, unit_id, test, passed=True, reason=""):
    url = reverse("blood-unit-tests", args=[unit_id])
    return api.post(url, {"test": test, "passed": passed, "reason": reason}, format="json")


def act(api, unit_id, action, reason=""):
    url = reverse("blood-unit-action", args=[unit_id])
    return api.post(url, {"action": action, "reason": reason}, format="json")


@pytest.fixture
def bank():
    """A hospital and a signed-in blood bank officer who works there."""
    h = hospital()
    return h, client_as(Role.BLOOD_BANK, h)


# ── #17 Blood unit registration ───────────────────────────────────────────────────────────────────


def test_TC_BLD_01_register_a_unit_with_all_required_fields(bank):
    """#17, AC "Unit has unique ID, blood group, component, collection date, expiry date and storage
    location".
    Given a blood bank officer  When they register unit DIN-0001 (O- red cells)
    Then the API answers 201 with every field, the unit starts quarantined at the officer's hospital,
    and the registration is audit-logged."""
    h, api = bank

    res = register(api)

    assert res.status_code == 201, res.content
    body = res.json()
    assert {"id", "group", "component", "collectedAt", "expiresAt", "location"} <= body.keys()
    assert (body["id"], body["group"], body["component"]) == ("DIN-0001", "O-", "redCells")
    unit = BloodUnit.objects.get(donation_number="DIN-0001")
    assert unit.status == UnitStatus.QUARANTINED and unit.hospital == h
    assert audit_actions(unit) == ["bloodunit.registered"]


@pytest.mark.parametrize(
    ("component", "shelf_days"), [("redCells", 42), ("platelets", 5), ("plasma", 365), ("cryo", 365)]
)
def test_TC_BLD_02_expiry_defaults_from_the_components_shelf_life(bank, component, shelf_days):
    """#17, AC "Expiry date defaults from component shelf life".
    Given no expiry date is sent  When a unit of `component` is registered
    Then its expiry is the collection time plus that component's shelf life."""
    _, api = bank

    register(api, component=component)

    unit = BloodUnit.objects.get(donation_number="DIN-0001")
    assert unit.expires_at - unit.collected_at == timedelta(days=shelf_days)


def test_TC_BLD_03_expiry_cannot_precede_collection(bank):
    """#17, AC "Expiry date ... cannot precede collection date".
    When a unit is registered with an expiry a day before its collection
    Then the API answers 400 on expiresAt and nothing is saved."""
    _, api = bank
    collected = clock.now() - timedelta(hours=2)

    res = register(
        api, collectedAt=collected.isoformat(), expiresAt=(collected - timedelta(days=1)).isoformat()
    )

    assert res.status_code == 400
    assert "expiresAt" in res.json()
    assert not BloodUnit.objects.exists()


def test_TC_BLD_04_collection_cannot_be_in_the_future(bank):
    """#17, negative. When a unit is registered as collected tomorrow  Then the API answers 400."""
    _, api = bank

    res = register(api, collectedAt=(clock.now() + timedelta(days=1)).isoformat())

    assert res.status_code == 400
    assert "collectedAt" in res.json()


def test_TC_BLD_05_duplicate_unit_ids_are_rejected(bank):
    """#17, AC "Duplicate unit IDs are rejected".
    Given DIN-0001 is registered  When it is registered again (even by another hospital)
    Then the API answers 400 and there is still one unit."""
    _, api = bank
    register(api)

    res = register(client_as(Role.BLOOD_BANK, hospital()))

    assert res.status_code == 400
    assert BloodUnit.objects.count() == 1


# ── #18 Blood collection and testing status ───────────────────────────────────────────────────────


def test_TC_BLD_06_a_new_unit_is_quarantined_with_every_test_still_missing(bank):
    """#18, AC "Units start as 'quarantined' until all tests pass".
    Given a newly registered unit  When its detail is opened
    Then it is quarantined and all five mandatory tests (HIV, HBV, HCV, syphilis, malaria) are missing."""
    _, api = bank
    register(api)

    detail = api.get(reverse("blood-unit", args=["DIN-0001"])).json()

    assert detail["status"] == "quarantined"
    assert detail["missingTests"] == REQUIRED_TESTS
    assert set(REQUIRED_TESTS) == {"hiv", "hbv", "hcv", "syphilis", "malaria"}


def test_TC_BLD_07_the_unit_becomes_available_only_when_the_last_test_passes(bank):
    """#18, AC "Units start as 'quarantined' until all tests pass".
    Given a quarantined unit  When the tests pass one by one
    Then it stays quarantined after each of the first four, and becomes available after the fifth."""
    _, api = bank
    register(api)

    for test in REQUIRED_TESTS[:-1]:
        assert record_test(api, "DIN-0001", test).json()["status"] == "quarantined"
    last = record_test(api, "DIN-0001", REQUIRED_TESTS[-1]).json()

    assert last["status"] == "available"
    assert last["missingTests"] == []


def test_TC_BLD_08_a_failed_test_discards_the_unit_with_its_reason(bank):
    """#18, AC "A failed test moves the unit to 'discarded' with a reason".
    Given a quarantined unit  When the HIV test is recorded as failed with reason "Reactive"
    Then the unit is discarded, the reason is kept on the result and in the audit log."""
    _, api = bank
    register(api)

    detail = record_test(api, "DIN-0001", "hiv", passed=False, reason="Reactive").json()

    assert detail["status"] == "discarded"
    assert detail["tests"][0]["reason"] == "Reactive"
    unit = BloodUnit.objects.get(donation_number="DIN-0001")
    assert "bloodunit.status_changed" in audit_actions(unit)


def test_TC_BLD_09_a_failed_test_needs_a_reason(bank):
    """#18, negative: validation. When a failed test is recorded with no reason
    Then the API answers 400 and the unit stays quarantined."""
    _, api = bank
    register(api)

    assert record_test(api, "DIN-0001", "hiv", passed=False).status_code == 400
    assert BloodUnit.objects.get().status == UnitStatus.QUARANTINED


def test_TC_BLD_10_screening_rules_cannot_be_bypassed(bank):
    """#18, negative: invalid state.
    Given a quarantined unit with only the HIV test passed
    When staff try to release it by hand, record HIV again, and (after it is discarded) record another test
    Then the release answers 409, the repeat 400, and the test on a discarded unit 409."""
    _, api = bank
    register(api)
    record_test(api, "DIN-0001", "hiv")

    assert act(api, "DIN-0001", "release").status_code == 409  # tests still missing
    assert record_test(api, "DIN-0001", "hiv").status_code == 400  # each test once per unit
    act(api, "DIN-0001", "discard", reason="Bag damaged")
    assert record_test(api, "DIN-0001", "hbv").status_code == 409  # only quarantined units are tested


def test_TC_BLD_11_only_available_units_appear_in_searches(bank):
    """#18, AC "Only 'available' units appear in searches".
    Given one available unit, and units that are quarantined, reserved, discarded, and "available" but past
    expiry  When the blood bank searches ?status=available
    Then only the one usable unit comes back."""
    h, api = bank
    good = blood_unit(h)
    for status in [UnitStatus.QUARANTINED, UnitStatus.RESERVED, UnitStatus.DISCARDED]:
        blood_unit(h, status=status)
    blood_unit(h, expires_in_days=-1)  # status still says available, but it has expired

    rows = api.get(UNITS, {"status": "available"}).json()

    assert [row["id"] for row in rows] == [good.donation_number]


# ── #19 Expiry alerts and stock levels ────────────────────────────────────────────────────────────


def test_TC_BLD_12_units_past_expiry_are_marked_expired_automatically(bank):
    """#19, AC "Units past expiry are automatically marked expired".
    Given an available unit whose expiry passed an hour ago  When the stock view is opened
    Then the unit's status is now "expired" in the database, and the change is audit-logged."""
    h, api = bank
    old = blood_unit(h, expires_in_days=-1 / 24)

    api.get(STOCK)

    assert reload(old).status == UnitStatus.EXPIRED
    assert "bloodunit.status_changed" in audit_actions(old)


def test_TC_BLD_13_near_expiry_uses_3_days_by_default_and_is_configurable(bank):
    """#19, AC "Near-expiry threshold (default 3 days) is configurable".
    Given one unit expiring in 2 days and one in 5 days
    When the stock view is opened with the default, then with nearExpiryDays=7
    Then the default flags only the 2-day unit, and 7 days flags both."""
    h, api = bank
    soon = blood_unit(h, expires_in_days=2)
    later = blood_unit(h, expires_in_days=5)

    default = api.get(STOCK).json()
    wider = api.get(STOCK, {"nearExpiryDays": 7}).json()

    assert default["nearExpiryDays"] == 3
    assert [u["id"] for u in default["nearExpiryUnits"]] == [soon.donation_number]
    assert {u["id"] for u in wider["nearExpiryUnits"]} == {soon.donation_number, later.donation_number}


@pytest.mark.parametrize("value", ["abc", "-1", "61"])
def test_TC_BLD_14_an_invalid_threshold_is_refused(bank, value):
    """#19, negative. When nearExpiryDays is not a number, or outside 0 to 60  Then the API answers 400."""
    _, api = bank

    assert api.get(STOCK, {"nearExpiryDays": value}).status_code == 400


def test_TC_BLD_15_stock_counts_per_group_and_component_with_low_stock_flag(bank):
    """#19, AC "Stock view shows counts per blood group and component with low-stock highlighting".
    Given 6 available O- red cell units, 2 available A+ red cell units and 1 quarantined A+ unit
    (the low-stock line is 5 units)
    When the stock view is opened
    Then there is a row for every group and component (8 x 4), O- red cells shows 6 and is not low,
    A+ red cells shows 2 available, 1 quarantined, and is flagged low."""
    h, api = bank
    for _ in range(6):
        blood_unit(h, group="O-")
    for _ in range(2):
        blood_unit(h, group="A+")
    blood_unit(h, group="A+", status=UnitStatus.QUARANTINED)

    stock = api.get(STOCK).json()
    rows = {(row["group"], row["component"]): row for row in stock["rows"]}

    assert len(rows) == 8 * 4
    assert stock["lowStockUnits"] == 5
    assert rows["O-", "redCells"]["available"] == 6 and rows["O-", "redCells"]["low"] is False
    a_pos = rows["A+", "redCells"]
    assert (a_pos["available"], a_pos["quarantined"], a_pos["low"]) == (2, 1, True)


# ── Access and own-hospital rules ─────────────────────────────────────────────────────────────────


def test_TC_BLD_16_doctors_view_blood_but_cannot_register_or_change_it():
    """Access table: doctors have "view" on blood.
    Given a doctor  When they list units, register one, and record a test
    Then the list loads (200), and both changes are refused (403)."""
    h = hospital()
    unit = blood_unit(h, status=UnitStatus.QUARANTINED)
    doctor = client_as(Role.DOCTOR, h)

    assert doctor.get(UNITS).status_code == 200
    assert register(doctor).status_code == 403
    assert record_test(doctor, unit.donation_number, "hiv").status_code == 403


@pytest.mark.parametrize("role", [Role.NURSE, Role.PHARMACIST, Role.PATIENT])
def test_TC_BLD_17_roles_without_blood_access_are_refused(role):
    """Access table: nurses, pharmacists and patients have no access to the blood bank.
    Given such a user  When they list units or open the stock view  Then both answer 403."""
    api = client_as(role, hospital())

    assert api.get(UNITS).status_code == 403
    assert api.get(STOCK).status_code == 403


def test_TC_BLD_18_another_hospitals_units_are_hidden_and_untouchable():
    """Negative: another hospital's record.
    Given a unit at hospital B  When blood bank staff at hospital A list units, open it, test it and issue it
    Then it is not listed, and the detail, the test and the action all answer 404; the unit is unchanged."""
    theirs = blood_unit(hospital(), status=UnitStatus.QUARANTINED)
    api = client_as(Role.BLOOD_BANK, hospital())
    unit_id = theirs.donation_number

    assert api.get(UNITS).json() == []
    assert api.get(reverse("blood-unit", args=[unit_id])).status_code == 404
    assert record_test(api, unit_id, "hiv").status_code == 404
    assert act(api, unit_id, "issue").status_code == 404
    assert reload(theirs).status == UnitStatus.QUARANTINED
    assert not theirs.tests.exists()


def test_TC_BLD_19_signed_out_visitors_are_refused():
    """Security. Given nobody is signed in  When blood units are requested  Then the API refuses it."""
    blood_unit(hospital())

    assert client().get(UNITS).status_code in (401, 403)
