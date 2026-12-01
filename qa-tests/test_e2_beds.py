"""QA tests: E2 Resource management, beds.

Stories:  #23 Bed registry · #24 Real-time bed availability · #25 Bed capacity monitoring
API:      GET  /api/beds/                        the bed board (wards and beds of the user's hospital)
          POST /api/beds/<label>/actions/        {"action": "discharge"} moves one bed to its next status

Each test is one test case (TC-BED-xx). Its docstring names the story, the acceptance criterion it checks,
and the Given / When / Then. Negative cases follow the team's rule (assignment §5.3): wrong role, another
hospital's record, and an invalid state.
"""

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.audit.models import AuditLog
from apps.hospitals.models import BedStatus, BedType
from qa_support import audit_actions, bed, client, client_as, hospital, reload, user, ward

pytestmark = pytest.mark.django_db


def act(api, label, action):
    """Press one status button on the bed board."""
    return api.post(reverse("bed-action", args=[label]), {"action": action}, format="json")


# ── #23 Bed registry ──────────────────────────────────────────────────────────────────────────────


def test_TC_BED_01_bed_types_cover_the_five_required_types():
    """#23, AC "Bed types include ICU, emergency, general, isolation, NICU".
    Given the bed model  When we list its types  Then all five required types are there."""
    assert {"icu", "emergency", "general", "isolation", "nicu"} <= set(BedType.values)


def test_TC_BED_02_every_bed_belongs_to_a_ward_of_its_hospital():
    """#23, AC "Each bed belongs to a ward".
    Given a ward at a hospital with an ICU bed  When a nurse there opens the bed board
    Then the bed is listed under that ward with its type, and the bed belongs to the ward's hospital."""
    h = hospital()
    icu = ward(h, "ICU")
    b = bed(icu, bed_type="icu")

    board = client_as(Role.NURSE, h).get(reverse("bed-board")).json()

    assert board["wards"] == [{"id": icu.code, "name": "ICU", "kind": "Intensive care"}]
    assert board["beds"][0]["ward"] == icu.code
    assert board["beds"][0]["type"] == "icu"
    assert reload(b).hospital == h  # a bed's hospital is always its ward's hospital


# ── #24 Real-time bed availability ────────────────────────────────────────────────────────────────


def test_TC_BED_03_bed_statuses_cover_the_required_set():
    """#24, AC "Statuses: available, occupied, cleaning, out of service, reserved" ("available" is "free").
    Given the bed model  When we list its statuses  Then all five are there."""
    assert set(BedStatus.values) == {"free", "occupied", "cleaning", "outOfService", "reserved"}


def test_TC_BED_04_a_bed_goes_through_its_whole_day_one_click_per_step():
    """#24, AC "Status change is one click from the ward view".
    Given a free bed  When a nurse reserves, admits, discharges and marks it ready (one request each)
    Then each request answers 200 with the new status, and the bed ends free again."""
    h = hospital()
    b = bed(ward(h))
    nurse = client_as(Role.NURSE, h)

    steps = [("reserve", "reserved"), ("admit", "occupied"), ("discharge", "cleaning"), ("markReady", "free")]
    for action, expected in steps:
        res = act(nurse, b.label, action)
        assert res.status_code == 200, (action, res.content)
        assert res.json()["status"] == expected

    assert reload(b).status == BedStatus.FREE


def test_TC_BED_05_out_of_service_and_back():
    """#24. Given a free bed  When it is taken out of service and then returned
    Then it goes out of service, and comes back through cleaning (never straight to free)."""
    h = hospital()
    b = bed(ward(h))
    nurse = client_as(Role.NURSE, h)

    assert act(nurse, b.label, "outOfService").json()["status"] == "outOfService"
    assert act(nurse, b.label, "returnToService").json()["status"] == "cleaning"


@pytest.mark.parametrize(
    ("start", "action"),
    [("occupied", "reserve"), ("cleaning", "admit"), ("free", "discharge"), ("outOfService", "markReady")],
)
def test_TC_BED_06_an_invalid_move_is_refused_and_changes_nothing(start, action):
    """#24, negative: invalid state.
    Given a bed in `start`  When a nurse tries a move that isn't allowed from there
    Then the API answers 409 Conflict with a message, and the bed keeps its status."""
    h = hospital()
    b = bed(ward(h), status=start)

    res = act(client_as(Role.NURSE, h), b.label, action)

    assert res.status_code == 409
    assert "Can't" in res.json()["detail"]
    assert reload(b).status == start


def test_TC_BED_07_an_unknown_action_or_unknown_bed_is_refused():
    """#24, negative: bad input.
    Given a bed  When a nurse sends an action that doesn't exist, or a bed id that doesn't exist
    Then the API answers 400 for the action and 404 for the bed."""
    h = hospital()
    b = bed(ward(h))
    nurse = client_as(Role.NURSE, h)

    assert act(nurse, b.label, "teleport").status_code == 400
    assert act(nurse, "NO-SUCH-BED", "reserve").status_code == 404


def test_TC_BED_08_every_status_change_is_audit_logged_with_who_and_what():
    """#24, AC "Changes are audit-logged".
    Given a free bed  When a nurse reserves it
    Then the audit log has one bed.status_changed entry naming the nurse, the bed, and before/after."""
    h = hospital()
    b = bed(ward(h))
    nurse = user(Role.NURSE, h)

    act(client(nurse), b.label, "reserve")

    assert audit_actions(b) == ["bed.status_changed"]
    entry = AuditLog.objects.get(action="bed.status_changed")
    assert entry.actor_email == nurse.email
    assert entry.before == {"status": "free"} and entry.after == {"status": "reserved"}


def test_TC_BED_09_a_nurse_cannot_change_another_hospitals_bed():
    """#24, negative: another hospital's record.
    Given a bed at hospital B  When a nurse at hospital A tries to reserve it
    Then the API answers 404 (as if the bed didn't exist) and the bed is unchanged."""
    a, b_hospital = hospital(), hospital()
    their_bed = bed(ward(b_hospital))

    res = act(client_as(Role.NURSE, a), their_bed.label, "reserve")

    assert res.status_code == 404
    assert reload(their_bed).status == BedStatus.FREE


def test_TC_BED_10_doctors_can_view_beds_but_not_change_them():
    """Access table: doctors have "view" on beds.
    Given a free bed  When a doctor at the hospital opens the board and then tries to reserve the bed
    Then the board loads (200) but the change is refused (403) and the bed stays free."""
    h = hospital()
    b = bed(ward(h))
    doctor = client_as(Role.DOCTOR, h)

    assert doctor.get(reverse("bed-board")).status_code == 200
    assert act(doctor, b.label, "reserve").status_code == 403
    assert reload(b).status == BedStatus.FREE


@pytest.mark.parametrize("role", [Role.BLOOD_BANK, Role.PHARMACIST, Role.PATIENT])
def test_TC_BED_11_roles_without_bed_access_are_refused(role):
    """Access table: blood bank, pharmacist and patient have no access to beds.
    Given a user with one of those roles  When they open the bed board  Then the API answers 403."""
    assert client_as(role, hospital()).get(reverse("bed-board")).status_code == 403


def test_TC_BED_12_signed_out_visitors_are_refused():
    """Security. Given nobody is signed in  When the bed board is requested  Then the API refuses it."""
    assert client().get(reverse("bed-board")).status_code in (401, 403)


# ── #25 Bed capacity monitoring ───────────────────────────────────────────────────────────────────


def test_TC_BED_13_the_board_gives_what_occupancy_per_ward_and_type_is_worked_out_from():
    """#25, AC "Occupancy % per ward and bed type". The percentage itself is worked out on the page
    (frontend/src/features/beds/beds.ts); this checks the API gives it the right data.
    Given an ICU ward with 3 of 4 beds occupied and a general ward with 0 of 2
    When a nurse opens the bed board
    Then counting the beds per ward gives 75% for the ICU and 0% for the general ward."""
    h = hospital()
    icu, general = ward(h, "ICU"), ward(h, "General")
    for status in ["occupied", "occupied", "occupied", "free"]:
        bed(icu, status=status, bed_type="icu")
    for _ in range(2):
        bed(general, bed_type="general")

    beds = client_as(Role.NURSE, h).get(reverse("bed-board")).json()["beds"]

    def occupancy(ward_code):
        in_ward = [b for b in beds if b["ward"] == ward_code]
        return round(100 * sum(b["status"] == "occupied" for b in in_ward) / len(in_ward))

    assert occupancy(icu.code) == 75
    assert occupancy(general.code) == 0
    assert {b["type"] for b in beds} == {"icu", "general"}  # so the page can also group by bed type


def test_TC_BED_14_the_board_shows_only_the_users_own_hospital():
    """#25 / privacy. Given beds at hospitals A and B  When a nurse at A opens the board
    Then only A's wards and beds are listed, so A's occupancy isn't mixed with B's."""
    a, b = hospital(), hospital()
    mine = bed(ward(a))
    bed(ward(b))

    board = client_as(Role.NURSE, a).get(reverse("bed-board")).json()

    assert [x["id"] for x in board["beds"]] == [mine.label]
    assert len(board["wards"]) == 1
