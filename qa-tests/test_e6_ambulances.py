"""QA tests: E6 Transfers and logistics, ambulances.

Stories:  #50 Ambulance registry · #51 Ambulance dispatch and trip tracking
API:      GET/POST /api/ambulances/                 list / register ambulances
          POST     /api/ambulances/<id>/actions/    manual status: startMaintenance, outOfService, ...
          POST     /api/transfers/<id>/trips/       {"ambulance": <id>} send an ambulance with a transfer
          POST     /api/trips/<id>/actions/         {"action": "depart" | "arrive" | "complete"}

The scenario for trips: CityCare General's case needs 2 O- units; Seaview has approved a transfer of them.
A nurse at Seaview (nurses may edit ambulances) sends one of Seaview's ambulances to carry them.

Trip lifecycle: dispatched -> en route -> arrived -> completed (simulated; no live GPS).
Each test is one test case (TC-AMB-xx): story, acceptance criterion, Given / When / Then.
"""

from dataclasses import dataclass

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.ambulances.models import Ambulance, AmbulanceStatus, Trip, TripStatus
from apps.transfers.services import approve, request_transfer
from qa_support import (
    ambulance,
    audit_actions,
    blood_need,
    blood_unit,
    client,
    client_as,
    emergency_case,
    hospital,
    reload,
    user,
)

pytestmark = pytest.mark.django_db

LIST = reverse("ambulance-list")


def register(api, **fields):
    return api.post(LIST, {"identifier": "amb-04", "type": "advanced", **fields}, format="json")


def manual(api, amb, action):
    return api.post(reverse("ambulance-action", args=[amb.pk]), {"action": action}, format="json")


# ── #50 Ambulance registry ────────────────────────────────────────────────────────────────────────


def test_TC_AMB_01_register_an_ambulance_with_identifier_type_base_and_status():
    """#50, AC "Ambulance has identifier, type, base hospital and status".
    Given a nurse at Seaview  When they register "amb-04", advanced life support
    Then the API answers 201 with tag AMB-04, type advanced, base hospital Seaview and status available,
    and the registration is audit-logged."""
    seaview = hospital("Seaview")

    res = register(client_as(Role.NURSE, seaview))

    assert res.status_code == 201, res.content
    body = res.json()
    assert (body["identifier"], body["type"], body["hospital"], body["status"]) == (
        "AMB-04",
        "advanced",
        "Seaview",
        "available",
    )
    assert audit_actions(Ambulance.objects.get()) == ["ambulance.registered"]


def test_TC_AMB_02_invalid_or_duplicate_ambulances_are_refused():
    """#50, negative: validation.
    Given AMB-04 is registered at Seaview  When a nurse there registers "Amb-04" again, or a type "bicycle"
    Then both answer 400 and there is still one ambulance."""
    seaview = hospital()
    nurse = client_as(Role.NURSE, seaview)
    register(nurse)

    assert register(nurse, identifier="Amb-04").status_code == 400
    assert register(nurse, identifier="AMB-05", type="bicycle").status_code == 400
    assert Ambulance.objects.count() == 1


def test_TC_AMB_03_an_admin_without_a_hospital_must_pick_the_base_hospital():
    """#50, "registered with their base hospital".
    Given the CityCare network admin (no hospital of their own)
    When they register an ambulance without a hospital, then with hospitalId = Seaview
    Then the first answers 400 on hospitalId and the second is registered at Seaview."""
    seaview = hospital("Seaview")
    admin = client_as(Role.ADMIN)

    assert "hospitalId" in register(admin).json()
    res = register(admin, hospitalId=seaview.pk)
    assert res.status_code == 201 and res.json()["hospital"] == "Seaview"


def test_TC_AMB_04_staff_see_only_their_own_hospitals_ambulances_and_can_filter():
    """#50. Given 2 ambulances at Seaview (one in maintenance) and 1 at another hospital
    When a nurse at Seaview lists ambulances, and lists ?status=available
    Then they see Seaview's 2, and the filter leaves only the available one."""
    seaview = hospital()
    ready = ambulance(seaview)
    ambulance(seaview, status=AmbulanceStatus.MAINTENANCE)
    ambulance(hospital())
    nurse = client_as(Role.NURSE, seaview)

    assert len(nurse.get(LIST).json()) == 2
    assert [a["id"] for a in nurse.get(LIST, {"status": "available"}).json()] == [ready.pk]


def test_TC_AMB_05_status_is_changed_by_hand_but_never_to_on_trip():
    """#50 status. Given an available ambulance
    When a nurse sends it to maintenance, finishes, and then tries to mark it "dispatch" by hand
    Then maintenance works (200 each way), but dispatch is refused (409): only a trip sends an ambulance."""
    seaview = hospital()
    amb = ambulance(seaview)
    nurse = client_as(Role.NURSE, seaview)

    assert manual(nurse, amb, "startMaintenance").json()["status"] == "maintenance"
    assert manual(nurse, amb, "finishMaintenance").json()["status"] == "available"
    assert manual(nurse, amb, "dispatch").status_code == 409
    assert reload(amb).status == AmbulanceStatus.AVAILABLE


def test_TC_AMB_06_roles_and_hospitals_without_ambulance_rights_are_refused():
    """Access table and own-hospital rule.
    Given an ambulance at Seaview
    When a doctor (view only) registers one, a blood bank officer (no access) lists them, and a nurse at
    another hospital changes Seaview's ambulance
    Then the answers are 403, 403 and 404."""
    seaview = hospital()
    amb = ambulance(seaview)

    assert register(client_as(Role.DOCTOR, seaview)).status_code == 403
    assert client_as(Role.BLOOD_BANK, seaview).get(LIST).status_code == 403
    assert manual(client_as(Role.NURSE, hospital()), amb, "startMaintenance").status_code == 404


# ── #51 Ambulance dispatch and trip tracking ──────────────────────────────────────────────────────


@dataclass
class Run:
    supplier: object
    receiver: object
    transfer: object  # approved: Seaview holds 2 O- units for CityCare General's case
    amb: object  # an available ambulance at Seaview
    dispatcher: object  # API client: nurse at Seaview
    receiver_bank: object  # API client: blood bank at CityCare General


@pytest.fixture
def run():
    receiver = hospital("CityCare General")
    supplier = hospital("Seaview", lat="24.810000", lon="67.030000")
    case = emergency_case(receiver, severity="critical", **blood_need("O-", quantity=2))
    blood_unit(supplier, "O-")
    blood_unit(supplier, "O-")
    transfer = request_transfer(
        case.items.get(), supplier=supplier, quantity=2, actor=user(Role.NURSE, receiver)
    )
    transfer = approve(transfer, actor=user(Role.BLOOD_BANK, supplier))
    return Run(
        supplier=supplier,
        receiver=receiver,
        transfer=transfer,
        amb=ambulance(supplier),
        dispatcher=client(user(Role.NURSE, supplier)),
        receiver_bank=client(user(Role.BLOOD_BANK, receiver)),
    )


def send(run, amb=None, api=None):
    url = reverse("transfer-trips", args=[run.transfer.pk])
    return (api or run.dispatcher).post(url, {"ambulance": (amb or run.amb).pk}, format="json")


def step(api, trip_id, action):
    return api.post(reverse("trip-action", args=[trip_id]), {"action": action}, format="json")


def test_TC_AMB_07_an_available_ambulance_is_dispatched_with_the_transfer(run):
    """#51. Given an approved transfer and an available ambulance at Seaview
    When Seaview's nurse dispatches it
    Then the API answers 201 with a "dispatched" trip and an ETA in minutes, the ambulance is now on a trip,
    the transfer is "dispatched", and the dispatch is audit-logged."""
    res = send(run)

    assert res.status_code == 201, res.content
    trip = res.json()
    assert trip["status"] == "dispatched"
    assert trip["etaMinutes"] > 0
    assert reload(run.amb).status == AmbulanceStatus.DISPATCHED
    assert reload(run.transfer).status == "dispatched"
    assert audit_actions(Trip.objects.get()) == ["trip.dispatched"]


@pytest.mark.parametrize("status", [AmbulanceStatus.MAINTENANCE, AmbulanceStatus.OUT_OF_SERVICE])
def test_TC_AMB_08_only_available_ambulances_can_be_dispatched(run, status):
    """#51, AC "Only available ambulances can be dispatched".
    Given Seaview's ambulance is in maintenance (or out of service)  When the nurse dispatches it
    Then the API answers 409, no trip is created, and the transfer is still approved."""
    run.amb.status = status
    run.amb.save()

    assert send(run).status_code == 409
    assert not Trip.objects.exists()
    assert reload(run.transfer).status == "approved"


def test_TC_AMB_09_an_ambulance_on_a_trip_cannot_take_a_second_one(run):
    """#51, negative: busy. Given the ambulance is already carrying this transfer
    When the nurse tries to dispatch it again  Then the API answers 409 and there is still one trip."""
    send(run)

    assert send(run).status_code == 409
    assert Trip.objects.count() == 1


def test_TC_AMB_10_the_trip_goes_through_its_states_with_timestamps(run):
    """#51, AC "Trip states: dispatched, en route, arrived, completed (simulated)".
    Given a dispatched trip  When the nurse marks it departed, arrived and completed
    Then it goes en route (the transfer goes in transit), arrived, then completed, each step stamping its
    time; on completion the ambulance is available again. The transfer stays in transit until the
    receiver confirms receipt, which then works (200, delivered)."""
    trip_id = send(run).json()["id"]

    departed = step(run.dispatcher, trip_id, "depart").json()
    assert departed["status"] == "enRoute" and departed["departedAt"]
    assert reload(run.transfer).status == "inTransit"

    arrived = step(run.dispatcher, trip_id, "arrive").json()
    assert arrived["status"] == "arrived" and arrived["arrivedAt"]

    completed = step(run.dispatcher, trip_id, "complete").json()
    assert completed["status"] == "completed" and completed["completedAt"]
    assert reload(run.amb).status == AmbulanceStatus.AVAILABLE
    assert reload(run.transfer).status == "inTransit"

    url = reverse("transfer-action", args=[run.transfer.pk])
    receipt = run.receiver_bank.post(url, {"action": "deliver"}, format="json")
    assert receipt.status_code == 200 and receipt.json()["status"] == "delivered"


def test_TC_AMB_11_trip_steps_cannot_be_skipped(run):
    """#51, negative: invalid state. Given a dispatched trip  When the nurse marks it completed straight away,
    or sends a made-up step  Then both answer 409 and the trip is still dispatched."""
    trip_id = send(run).json()["id"]

    assert step(run.dispatcher, trip_id, "complete").status_code == 409
    assert step(run.dispatcher, trip_id, "teleport").status_code == 409
    assert Trip.objects.get().status == TripStatus.DISPATCHED


def test_TC_AMB_12_the_receiving_hospital_cannot_dispatch_or_drive_the_trip(run):
    """#51, negative: wrong hospital. Only the supplier sends and moves the ambulance.
    Given an approved transfer  When a nurse at CityCare General (the receiver) dispatches an ambulance,
    and then, once Seaview has dispatched one, tries to mark it departed
    Then both answer 403."""
    receiver_nurse = client(user(Role.NURSE, run.receiver))
    assert send(run, api=receiver_nurse).status_code == 403

    trip_id = send(run).json()["id"]
    assert step(receiver_nurse, trip_id, "depart").status_code == 403
    assert Trip.objects.get().status == TripStatus.DISPATCHED


def test_TC_AMB_13_only_an_ambulance_based_at_the_supplier_can_carry_its_transfer(run):
    """#51, negative. Given an available ambulance based at CityCare General (the receiver)
    When the network admin tries to send it to carry Seaview's transfer
    Then the API answers 400 and no trip is created."""
    wrong_base = ambulance(run.receiver)

    res = send(run, amb=wrong_base, api=client_as(Role.ADMIN))

    assert res.status_code == 400
    assert "ambulance" in res.json()
    assert not Trip.objects.exists()


def test_TC_AMB_14_a_trip_needs_an_approved_transfer(run):
    """#51, negative: invalid state. Given the transfer was cancelled before any ambulance left
    When the nurse tries to dispatch an ambulance for it  Then the API answers 409."""
    url = reverse("transfer-action", args=[run.transfer.pk])
    client(user(Role.NURSE, run.receiver)).post(
        url, {"action": "cancel", "reason": "Not needed"}, format="json"
    )

    assert send(run).status_code == 409
    assert reload(run.amb).status == AmbulanceStatus.AVAILABLE
