"""QA tests: E2 Resource management, equipment.

Stories:  #26 Equipment registry · #27 Equipment operational status
API:      GET  /api/equipment/?type=&status=&q=    the user's hospital's equipment, filtered
          POST /api/equipment/                     register a piece of equipment
          POST /api/equipment/<id>/actions/        {"action": "startMaintenance"} change its status

Each test is one test case (TC-EQP-xx): story, acceptance criterion, Given / When / Then.
"""

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.equipment.models import Equipment, EquipmentStatus
from apps.matching.candidates import candidates_for_case
from qa_support import (
    audit_actions,
    client_as,
    emergency_case,
    equipment,
    hospital,
    reload,
    ventilator_need,
)

pytestmark = pytest.mark.django_db

LIST = reverse("equipment-list")


def register(api, **fields):
    data = {"identifier": "vent-101", "type": "ventilator", "name": "Drager V500", "location": "ICU bay 3"}
    return api.post(LIST, {**data, **fields}, format="json")


def act(api, item, action):
    return api.post(reverse("equipment-action", args=[item.pk]), {"action": action}, format="json")


# ── #26 Equipment registry ────────────────────────────────────────────────────────────────────────


def test_TC_EQP_01_register_equipment_with_type_identifier_location_and_status():
    """#26, AC "Equipment has type, identifier, location and status".
    Given a nurse at a hospital  When they register a ventilator
    Then the API answers 201 with its type, tag (upper-cased), location and status "available",
    it belongs to the nurse's hospital, and the registration is audit-logged."""
    h = hospital()

    res = register(client_as(Role.NURSE, h))

    assert res.status_code == 201, res.content
    body = res.json()
    assert (body["identifier"], body["type"], body["location"], body["status"]) == (
        "VENT-101",
        "ventilator",
        "ICU bay 3",
        "available",
    )
    saved = Equipment.objects.get(pk=body["id"])
    assert saved.hospital == h
    assert audit_actions(saved) == ["equipment.registered"]


def test_TC_EQP_02_an_asset_tag_is_unique_within_a_hospital_ignoring_case():
    """#26, negative: duplicate.
    Given VENT-101 is registered at hospital A
    When a nurse at A registers "vent-101" again, and a nurse at B registers VENT-101
    Then A's duplicate is refused with 400, but B's is accepted (tags are unique per hospital)."""
    a, b = hospital(), hospital()
    nurse_a = client_as(Role.NURSE, a)
    register(nurse_a, identifier="VENT-101")

    duplicate = register(nurse_a, identifier="vent-101")

    assert duplicate.status_code == 400
    assert "identifier" in duplicate.json()
    assert register(client_as(Role.NURSE, b), identifier="VENT-101").status_code == 201


@pytest.mark.parametrize(
    ("field", "value"), [("type", "toaster"), ("location", "   "), ("identifier", "   ")]
)
def test_TC_EQP_03_invalid_fields_are_refused(field, value):
    """#26, negative: validation.
    Given a nurse  When they register equipment with an unknown type, a blank location or a blank tag
    Then the API answers 400 naming that field, and nothing is saved."""
    res = register(client_as(Role.NURSE, hospital()), **{field: value})

    assert res.status_code == 400
    assert field in res.json()
    assert not Equipment.objects.exists()


def test_TC_EQP_04_the_list_filters_by_type_and_status():
    """#26, AC "Filterable by type and status".
    Given an available ventilator, a ventilator in maintenance and an available monitor
    When a nurse lists ?type=ventilator&status=available
    Then only the available ventilator is returned."""
    h = hospital()
    wanted = equipment(h, "ventilator")
    equipment(h, "ventilator", status=EquipmentStatus.MAINTENANCE)
    equipment(h, "monitor")

    rows = client_as(Role.NURSE, h).get(LIST, {"type": "ventilator", "status": "available"}).json()

    assert [row["id"] for row in rows] == [wanted.pk]


def test_TC_EQP_05_the_list_shows_only_the_users_own_hospital():
    """#26 / own-hospital rule. Given equipment at hospitals A and B  When a nurse at A lists equipment
    Then only A's equipment is returned."""
    a, b = hospital(), hospital()
    mine = equipment(a)
    equipment(b)

    rows = client_as(Role.NURSE, a).get(LIST).json()

    assert [row["id"] for row in rows] == [mine.pk]


# ── #27 Equipment operational status ──────────────────────────────────────────────────────────────


def test_TC_EQP_06_statuses_cover_the_required_set():
    """#27, AC "Statuses: available, in use, maintenance, out of service".
    Given the equipment model  When we list its statuses  Then all four are there (plus "reserved", which
    a hold for an emergency case uses)."""
    assert {"available", "inUse", "maintenance", "outOfService"} <= set(EquipmentStatus.values)


def test_TC_EQP_07_equipment_moves_through_its_lifecycle():
    """#27. Given an available ventilator  When a nurse uses it, releases it, sends it to maintenance,
    finishes maintenance, takes it out of service and returns it to service
    Then each step answers 200 with the expected status, and every step is audit-logged."""
    h = hospital()
    vent = equipment(h)
    nurse = client_as(Role.NURSE, h)

    steps = [
        ("use", "inUse"),
        ("release", "available"),
        ("startMaintenance", "maintenance"),
        ("finishMaintenance", "available"),
        ("outOfService", "outOfService"),
        ("returnToService", "maintenance"),  # back through a check, never straight to available
    ]
    for action, expected in steps:
        res = act(nurse, vent, action)
        assert res.status_code == 200, (action, res.content)
        assert res.json()["status"] == expected

    assert audit_actions(vent) == ["equipment.status_changed"] * len(steps)


@pytest.mark.parametrize(
    ("start", "action"),
    [("available", "finishMaintenance"), ("inUse", "use"), ("outOfService", "use"), ("maintenance", "use")],
)
def test_TC_EQP_08_an_invalid_move_is_refused_and_changes_nothing(start, action):
    """#27, negative: invalid state.
    Given equipment in `start`  When a nurse tries a move not allowed from there
    Then the API answers 409 and the status is unchanged."""
    h = hospital()
    vent = equipment(h, status=start)

    assert act(client_as(Role.NURSE, h), vent, action).status_code == 409
    assert reload(vent).status == start


def test_TC_EQP_09_equipment_in_maintenance_is_not_offered_to_an_emergency():
    """#27, AC "Equipment in maintenance is excluded from matching".
    Given a case at hospital A needing a ventilator, with none at A, hospital B's only ventilator in
    maintenance and hospital C's available
    When the matching engine looks for hospitals that can help
    Then only C is offered, and once B's ventilator is back from maintenance, B is offered too."""
    a, b, c = hospital("A"), hospital("B", lat="24.900000"), hospital("C", lat="24.950000")
    case = emergency_case(a, **ventilator_need())
    in_maintenance = equipment(b, status=EquipmentStatus.MAINTENANCE)
    equipment(c)

    def offered():
        [item] = candidates_for_case(case)
        return {candidate.hospital.name for candidate in item.candidates}

    assert offered() == {"C"}
    act(client_as(Role.NURSE, b), in_maintenance, "finishMaintenance")
    assert offered() == {"B", "C"}


def test_TC_EQP_10_a_nurse_cannot_change_another_hospitals_equipment():
    """#27, negative: another hospital's record.
    Given a ventilator at hospital B  When a nurse at hospital A tries to use it
    Then the API answers 404 and the ventilator stays available."""
    vent = equipment(hospital())

    assert act(client_as(Role.NURSE, hospital()), vent, "use").status_code == 404
    assert reload(vent).status == EquipmentStatus.AVAILABLE


def test_TC_EQP_11_doctors_view_equipment_but_cannot_register_or_change_it():
    """Access table: doctors have "view" on equipment.
    Given a doctor at a hospital  When they list, register and change equipment
    Then the list loads (200), but registering and changing are refused (403)."""
    h = hospital()
    vent = equipment(h)
    doctor = client_as(Role.DOCTOR, h)

    assert doctor.get(LIST).status_code == 200
    assert register(doctor).status_code == 403
    assert act(doctor, vent, "use").status_code == 403


@pytest.mark.parametrize("role", [Role.BLOOD_BANK, Role.PHARMACIST, Role.PATIENT])
def test_TC_EQP_12_roles_without_equipment_access_are_refused(role):
    """Access table: blood bank, pharmacist and patient have no access to equipment.
    Given such a user  When they list equipment  Then the API answers 403."""
    assert client_as(role, hospital()).get(LIST).status_code == 403
