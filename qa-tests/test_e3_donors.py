"""QA tests: E3 Blood management, donors.

Stories:  #20 Donor registration · #21 Donor eligibility screening · #22 Donation appointments
API:      GET/POST /api/blood/donors/                       list / register donors
          GET      /api/blood/donors/<code>/                a donor, their eligibility and their units
          POST     /api/blood/donors/<code>/screening/      {"eligible": false, "reason": "..."}
          GET/POST /api/blood/appointments/                 list / book donation appointments
          POST     /api/blood/appointments/<id>/cancel/

Rules: at least 56 days between donations; appointments start on 30-minute slots; one donor per slot.
Donors are personal data, so only admins and blood bank staff see them.
Each test is one test case (TC-DNR-xx): story, acceptance criterion, Given / When / Then.
"""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.blood.models import DonationAppointment, Donor
from apps.core import clock
from qa_support import audit_actions, blood_unit, client_as, donor, hospital, reload

pytestmark = pytest.mark.django_db

DONORS = reverse("blood-donors")
UNITS = reverse("blood-units")
APPOINTMENTS = reverse("blood-appointments")


@pytest.fixture
def bank():
    """A hospital and a signed-in blood bank officer who works there."""
    h = hospital()
    return h, client_as(Role.BLOOD_BANK, h)


def slot(days_ahead=2, hour=10, minute=0):
    """A local appointment time in the future, on a 30-minute slot by default."""
    day = timezone.localtime(clock.now()) + timedelta(days=days_ahead)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def book(api, who, when):
    return api.post(APPOINTMENTS, {"donorId": who.code, "startsAt": when.isoformat()}, format="json")


def screen(api, who, **data):
    return api.post(reverse("blood-donor-screening", args=[who.code]), data, format="json")


def gave_blood(who, days_ago):
    """Record that `who` donated `days_ago` days ago: a unit of theirs collected then."""
    unit = blood_unit(who.hospital, group=who.blood_group)
    unit.donor = who
    unit.collected_at = clock.now() - timedelta(days=days_ago)
    unit.save()
    return unit


# ── #20 Donor registration ────────────────────────────────────────────────────────────────────────


def test_TC_DNR_01_register_a_donor_with_identity_blood_group_and_contact(bank):
    """#20, AC "Donor record stores synthetic identity, blood group and contact".
    Given a blood bank officer  When they register a donor with name, group, phone and email
    Then the API answers 201 with a generated code (DNR-xxxxx), the donor is eligible, belongs to the
    officer's hospital, and the registration is audit-logged."""
    h, api = bank

    res = api.post(
        DONORS,
        {"fullName": "Ayesha Test", "bloodGroup": "O-", "phone": "+92 300 1234567", "email": "a@example.com"},
        format="json",
    )

    assert res.status_code == 201, res.content
    body = res.json()
    assert body["id"].startswith("DNR-")
    assert (body["fullName"], body["bloodGroup"], body["phone"]) == ("Ayesha Test", "O-", "+92 300 1234567")
    assert body["eligible"] is True
    saved = Donor.objects.get(code=body["id"])
    assert saved.hospital == h
    assert audit_actions(saved) == ["donor.registered"]


@pytest.mark.parametrize(
    "fields",
    [
        {"fullName": "X", "bloodGroup": "Z+"},
        {"fullName": "X", "bloodGroup": "O-", "phone": "call me"},
        {"fullName": "X", "bloodGroup": "O-", "email": "not-an-email"},
        {"bloodGroup": "O-"},
    ],
    ids=["bad-group", "bad-phone", "bad-email", "no-name"],
)
def test_TC_DNR_02_invalid_donor_details_are_refused(bank, fields):
    """#20, negative: validation. When a donor is registered with an unknown blood group, a phone that
    isn't a number, a bad email, or no name  Then the API answers 400 and no donor is saved."""
    _, api = bank

    assert api.post(DONORS, fields, format="json").status_code == 400
    assert not Donor.objects.exists()


def test_TC_DNR_03_a_blood_unit_can_be_linked_to_its_donor(bank):
    """#20, AC "Blood units can be linked to a donor".
    Given an O- donor  When a unit is registered with their donorId
    Then the unit's detail names the donor, and the donor's page lists the unit."""
    h, api = bank
    who = donor(h, group="O-")

    res = api.post(
        UNITS,
        {
            "id": "DIN-7001",
            "group": "O-",
            "component": "redCells",
            "collectedAt": clock.now().isoformat(),
            "location": "Fridge 1",
            "donorId": who.code,
        },
        format="json",
    )

    assert res.status_code == 201, res.content
    assert api.get(reverse("blood-unit", args=["DIN-7001"])).json()["donorId"] == who.code
    donor_page = api.get(reverse("blood-donor", args=[who.code])).json()
    assert [u["id"] for u in donor_page["units"]] == ["DIN-7001"]


def test_TC_DNR_04_a_unit_must_match_its_donors_blood_group(bank):
    """#20, negative. Given an O- donor  When an A+ unit is registered as theirs
    Then the API answers 400 on donorId."""
    h, api = bank
    who = donor(h, group="O-")

    res = api.post(
        UNITS,
        {
            "id": "DIN-7002",
            "group": "A+",
            "component": "redCells",
            "collectedAt": clock.now().isoformat(),
            "location": "Fridge 1",
            "donorId": who.code,
        },
        format="json",
    )

    assert res.status_code == 400
    assert "donorId" in res.json()


# ── #21 Donor eligibility screening ───────────────────────────────────────────────────────────────


def test_TC_DNR_05_the_minimum_interval_between_donations_is_enforced(bank):
    """#21, AC "Minimum interval between donations enforced".
    Given a donor who gave blood 10 days ago
    When their page is opened, and a new unit from them collected today is registered
    Then they show as not eligible until 56 days after the last donation, and the unit is refused (400)."""
    h, api = bank
    who = donor(h, group="O-")
    last = gave_blood(who, days_ago=10)

    page = api.get(reverse("blood-donor", args=[who.code])).json()
    expected_from = timezone.localdate(last.collected_at) + timedelta(days=56)
    assert page["eligible"] is False
    assert page["eligibleFrom"] == expected_from.isoformat()

    res = api.post(
        UNITS,
        {
            "id": "DIN-7003",
            "group": "O-",
            "component": "redCells",
            "collectedAt": clock.now().isoformat(),
            "location": "Fridge 1",
            "donorId": who.code,
        },
        format="json",
    )
    assert res.status_code == 400
    assert "56 days" in res.json()["donorId"][0]


def test_TC_DNR_06_a_donor_who_gave_60_days_ago_is_eligible_again(bank):
    """#21, boundary. Given a donor who last gave 60 days ago (more than 56)  When their page is opened
    Then they are eligible."""
    h, api = bank
    who = donor(h)
    gave_blood(who, days_ago=60)

    assert api.get(reverse("blood-donor", args=[who.code])).json()["eligible"] is True


def test_TC_DNR_07_an_ineligible_donor_is_flagged_with_a_reason(bank):
    """#21, AC "Ineligible donors flagged with reason".
    Given an eligible donor  When screening marks them not eligible until next month, for low haemoglobin
    Then they show as not eligible with that reason and date, and the screening is audit-logged.
    When a later screening clears them  Then they are eligible again."""
    h, api = bank
    who = donor(h)
    until = clock.localdate() + timedelta(days=30)

    res = screen(api, who, eligible=False, reason="Low haemoglobin", deferredUntil=until.isoformat())

    assert res.status_code == 200
    body = res.json()
    assert (body["eligible"], body["ineligibleReason"], body["eligibleFrom"]) == (
        False,
        "Low haemoglobin",
        until.isoformat(),
    )
    assert "donor.screened" in audit_actions(who)
    assert screen(api, who, eligible=True).json()["eligible"] is True


def test_TC_DNR_08_screening_needs_a_reason_and_a_future_end_date(bank):
    """#21, negative: validation. When a donor is marked not eligible with no reason, or deferred until
    yesterday  Then both answer 400 and the donor stays eligible."""
    h, api = bank
    who = donor(h)
    yesterday = clock.localdate() - timedelta(days=1)

    assert screen(api, who, eligible=False).status_code == 400
    assert (
        screen(api, who, eligible=False, reason="Travel", deferredUntil=yesterday.isoformat()).status_code
        == 400
    )
    assert reload(who).deferral_reason == ""


# ── #22 Donation appointments ─────────────────────────────────────────────────────────────────────


def test_TC_DNR_09_an_eligible_donor_is_booked_into_a_slot(bank):
    """#22. Given an eligible donor  When they are booked for 10:00 in two days
    Then the API answers 201, the appointment is booked at the officer's hospital, and it is audit-logged."""
    h, api = bank
    who = donor(h)

    res = book(api, who, slot())

    assert res.status_code == 201, res.content
    assert res.json()["status"] == "booked"
    appointment = DonationAppointment.objects.get()
    assert appointment.hospital == h
    assert audit_actions(appointment) == ["appointment.booked"]


def test_TC_DNR_10_a_slot_cannot_be_double_booked(bank):
    """#22, AC "Appointments cannot be double-booked for the same slot".
    Given donor 1 is booked at 10:00  When donor 2 is booked at the same hospital at 10:00
    Then the API answers 400 and only one appointment exists. 10:30 is still free (201)."""
    h, api = bank
    first, second = donor(h), donor(h)
    book(api, first, slot(hour=10))

    res = book(api, second, slot(hour=10))

    assert res.status_code == 400
    assert "already booked" in res.json()["startsAt"][0]
    assert DonationAppointment.objects.count() == 1
    assert book(api, second, slot(hour=10, minute=30)).status_code == 201


def test_TC_DNR_11_only_eligible_donors_can_be_booked(bank):
    """#22, AC "Only eligible donors can be booked".
    Given a donor deferred for a month, and a donor who gave blood 10 days ago
    When each is booked for a slot in two days  Then both are refused with 400 and the reason."""
    h, api = bank
    deferred, recent = donor(h), donor(h)
    screen(api, deferred, eligible=False, reason="Recent tattoo",
           deferredUntil=(clock.localdate() + timedelta(days=30)).isoformat())  # fmt: skip
    gave_blood(recent, days_ago=10)

    for who in (deferred, recent):
        res = book(api, who, slot())
        assert res.status_code == 400
        assert "can't be booked" in res.json()["donorId"][0]
    assert not DonationAppointment.objects.exists()


@pytest.mark.parametrize(
    ("days_ahead", "minute"), [(2, 15), (-1, 0)], ids=["off-the-30-min-grid", "in-the-past"]
)
def test_TC_DNR_12_appointments_must_be_on_a_slot_and_in_the_future(bank, days_ahead, minute):
    """#22, negative: validation.
    When a donor is booked at 10:15 or for yesterday  Then the API answers 400."""
    h, api = bank

    assert book(api, donor(h), slot(days_ahead=days_ahead, minute=minute)).status_code == 400


def test_TC_DNR_13_cancelling_frees_the_slot_and_cannot_be_done_twice(bank):
    """#22. Given donor 1 is booked at 10:00  When the appointment is cancelled
    Then it shows cancelled, donor 2 can now take 10:00, and cancelling again answers 409."""
    h, api = bank
    first, second = donor(h), donor(h)
    appointment_id = book(api, first, slot()).json()["id"]
    cancel_url = reverse("blood-appointment-cancel", args=[appointment_id])

    assert api.post(cancel_url).json()["status"] == "cancelled"
    assert book(api, second, slot()).status_code == 201
    assert api.post(cancel_url).status_code == 409


# ── Privacy and access ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", [Role.DOCTOR, Role.NURSE, Role.PHARMACIST, Role.PATIENT])
def test_TC_DNR_14_only_blood_bank_and_admin_see_donors(role):
    """Privacy: donors are personal data, so only blood bank staff and admins have the donors module.
    Given a donor at a hospital  When a doctor, nurse, pharmacist or patient there lists donors
    Then the API answers 403."""
    h = hospital()
    donor(h)

    assert client_as(role, h).get(DONORS).status_code == 403


def test_TC_DNR_15_another_hospitals_donor_is_hidden():
    """Negative: another hospital's record.
    Given a donor at hospital B  When blood bank staff at hospital A list donors, open the donor, screen
    them and book them  Then the list is empty and the rest answer 404; nothing changes."""
    theirs = donor(hospital())
    api = client_as(Role.BLOOD_BANK, hospital())

    assert api.get(DONORS).json() == []
    assert api.get(reverse("blood-donor", args=[theirs.code])).status_code == 404
    assert screen(api, theirs, eligible=False, reason="x").status_code == 404
    assert book(api, theirs, slot()).status_code == 404
    assert reload(theirs).deferral_reason == ""
    assert not DonationAppointment.objects.exists()
