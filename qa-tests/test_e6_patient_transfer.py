"""QA tests: E6 Transfers and logistics, patient transfer.

Stories:  #63 Patient transfer need check · #64 Destination selection · #65 Transfer completion
API:      GET  /api/emergencies/<ref>/                     the case, with "transferFlag" (#63)
          POST /api/emergencies/<ref>/patient-transfer/    {"destinationId": <id>, "note"?} (#64)
          POST /api/patient-transfers/<id>/actions/        {"action": "arrive"} or {"action": "cancel",
                                                            "reason": "..."} (#65)

The scenario: a critical case at CityCare General needs 2 units of O- red cells and has none. Seaview has 2,
so instead of moving blood, the patient may be moved to Seaview. A doctor at CityCare General asks for the
move; a doctor at Seaview confirms the patient has arrived.

Each test is one test case (TC-PTR-xx): story, acceptance criterion, Given / When / Then.
"""

from dataclasses import dataclass

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.blood.models import BloodUnit, UnitStatus
from apps.emergencies.models import PatientTransfer
from apps.matching.reservations import reserve
from apps.transfers.services import approve, request_transfer
from qa_support import audit_actions, blood_need, blood_unit, client, emergency_case, hospital, reload, user

pytestmark = pytest.mark.django_db


@dataclass
class Move:
    sending: object  # CityCare General: where the patient is now
    destination: object  # Seaview: has what the case needs
    case: object
    sending_doctor: object  # API client
    receiving_doctor: object  # API client


def scenario(*, severity="critical", local_units=0, destination_units=2):
    sending = hospital("CityCare General")
    destination = hospital("Seaview", lat="24.810000", lon="67.030000")
    case = emergency_case(sending, severity=severity, **blood_need("O-", quantity=2))
    for _ in range(local_units):
        blood_unit(sending, "O-")
    for _ in range(destination_units):
        blood_unit(destination, "O-")
    return Move(
        sending=sending,
        destination=destination,
        case=case,
        sending_doctor=client(user(Role.DOCTOR, sending)),
        receiving_doctor=client(user(Role.DOCTOR, destination)),
    )


def case_page(api, case):
    return api.get(reverse("emergency-case", args=[case.reference])).json()


def ask(m, destination=None, api=None):
    url = reverse("emergency-case-patient-transfer", args=[m.case.reference])
    body = {"destinationId": (destination or m.destination).pk, "note": "Needs O- urgently"}
    return (api or m.sending_doctor).post(url, body, format="json")


def act(api, transfer_id, action, reason=""):
    url = reverse("patient-transfer-action", args=[transfer_id])
    return api.post(url, {"action": action, "reason": reason}, format="json")


# ── #63 Patient transfer need check ───────────────────────────────────────────────────────────────


def test_TC_PTR_01_a_critical_case_that_cannot_be_covered_locally_is_flagged():
    """#63, AC "Flag raised when local availability check fails for critical requirements".
    Given a critical case needing 2 O- units, with none at its hospital
    When a doctor there opens the case  Then "transferFlag" is true and the shortfall is 2."""
    m = scenario()

    page = case_page(m.sending_doctor, m.case)

    assert page["transferFlag"] is True
    assert page["shortfallTotal"] == 2


@pytest.mark.parametrize(
    ("severity", "local_units"),
    [("high", 0), ("critical", 2)],
    ids=["not-critical", "covered-locally"],
)
def test_TC_PTR_02_no_flag_when_the_case_is_not_critical_or_is_covered(severity, local_units):
    """#63, negative. Given a case that is only "high" (not critical), or a critical case whose hospital
    has the 2 units it needs  When a doctor opens it  Then "transferFlag" is false."""
    m = scenario(severity=severity, local_units=local_units)

    assert case_page(m.sending_doctor, m.case)["transferFlag"] is False


# ── #64 Patient transfer destination selection ────────────────────────────────────────────────────


def test_TC_PTR_03_the_recommended_destination_is_one_that_meets_the_need():
    """#64, AC "Uses multi-resource matching to recommend a destination".
    Given the case is short of 2 O- units, Seaview has 2, and a third hospital has none
    When the sending doctor asks the matching engine for candidates
    Then Seaview is offered as covering the need, and the empty hospital is not offered at all."""
    m = scenario()
    hospital("Empty Hospital", lat="24.900000")

    res = m.sending_doctor.get(reverse("emergency-case-candidates", args=[m.case.reference]))

    assert res.status_code == 200, res.content
    text = res.content.decode()
    assert "Seaview" in text
    assert "Empty Hospital" not in text


def test_TC_PTR_04_the_sending_doctor_asks_to_move_the_patient():
    """#64. Given the flagged case  When the doctor at CityCare General asks to move the patient to Seaview
    Then the API answers 201 with a "requested" move from CityCare General to Seaview, Seaview's match is
    saved with it, Seaview's stock is not reserved, and the request is audit-logged."""
    m = scenario()

    res = ask(m)

    assert res.status_code == 201, res.content
    body = res.json()
    assert body["status"] == "requested"
    assert (body["from"]["name"], body["to"]["name"]) == ("CityCare General", "Seaview")
    assert body["match"]  # Seaview's score and distance, as they were when asked
    seaview_stock = BloodUnit.objects.filter(hospital=m.destination)
    assert [u.status for u in seaview_stock] == [UnitStatus.AVAILABLE, UnitStatus.AVAILABLE]
    assert audit_actions(PatientTransfer.objects.get()) == ["patienttransfer.requested"]


def test_TC_PTR_05_the_destination_must_be_another_hospital_that_can_cover_the_case():
    """#64, negative: validation.
    When the doctor asks to move the patient to their own hospital, or to a hospital with no O- blood
    Then both answer 400 on destinationId and no move is created."""
    m = scenario()
    empty = hospital("Empty Hospital", lat="24.900000")

    for destination in (m.sending, empty):
        res = ask(m, destination=destination)
        assert res.status_code == 400
        assert "destinationId" in res.json()
    assert not PatientTransfer.objects.exists()


def test_TC_PTR_06_a_case_has_only_one_open_move_at_a_time():
    """#64, negative: duplicate. Given a requested move to Seaview  When the doctor asks again
    Then the API answers 409 and there is still one move."""
    m = scenario()
    ask(m)

    assert ask(m).status_code == 409
    assert PatientTransfer.objects.count() == 1


def test_TC_PTR_07_only_clinical_staff_at_the_cases_hospital_can_ask():
    """#64, negative: wrong hospital / wrong role.
    When a doctor at Seaview asks to move CityCare General's patient, and a pharmacist at CityCare General
    asks  Then Seaview's doctor gets 404 (they can't see the case) and the pharmacist 403."""
    m = scenario()

    assert ask(m, api=m.receiving_doctor).status_code == 404
    assert ask(m, api=client(user(Role.PHARMACIST, m.sending))).status_code == 403
    assert not PatientTransfer.objects.exists()


# ── #65 Patient transfer completion ───────────────────────────────────────────────────────────────


def test_TC_PTR_08_arrival_moves_the_case_to_the_receiving_hospital():
    """#65, AC "Arrival confirmation updates case ownership".
    Given a requested move to Seaview  When Seaview's doctor confirms the patient has arrived
    Then the move is "arrived" with who and when, the case now belongs to Seaview, Seaview's doctor can open
    it and CityCare General's no longer can, and the change of hospital is audit-logged."""
    m = scenario()
    transfer_id = ask(m).json()["id"]

    res = act(m.receiving_doctor, transfer_id, "arrive")

    assert res.status_code == 200, res.content
    assert res.json()["status"] == "arrived"
    assert res.json()["arrivedBy"] and res.json()["arrivedAt"]
    assert reload(m.case).hospital == m.destination
    assert "emergencyrequest.hospital_changed" in audit_actions(m.case)
    case_url = reverse("emergency-case", args=[m.case.reference])
    assert m.receiving_doctor.get(case_url).status_code == 200
    assert m.sending_doctor.get(case_url).status_code == 404


def test_TC_PTR_09_arrival_releases_the_sending_hospitals_holds():
    """#65. Given CityCare General had 1 O- unit and held it for the case before deciding to move the patient
    When Seaview confirms arrival
    Then that hold is released, so the unit is available at CityCare General again."""
    m = scenario(local_units=1)
    local_unit = BloodUnit.objects.get(hospital=m.sending)
    reserve(m.case.items.get(), hospital=m.sending, quantity=1, actor=user(Role.ADMIN, m.sending))
    assert reload(local_unit).status == UnitStatus.RESERVED
    transfer_id = ask(m).json()["id"]

    act(m.receiving_doctor, transfer_id, "arrive")

    assert reload(local_unit).status == UnitStatus.AVAILABLE


def test_TC_PTR_10_only_the_receiving_hospital_confirms_arrival():
    """#65, negative: wrong hospital. Given a requested move to Seaview
    When CityCare General's own doctor tries to confirm arrival  Then the API answers 403 and the case stays
    at CityCare General."""
    m = scenario()
    transfer_id = ask(m).json()["id"]

    assert act(m.sending_doctor, transfer_id, "arrive").status_code == 403
    assert reload(m.case).hospital == m.sending


def test_TC_PTR_11_the_patient_cannot_arrive_while_blood_for_them_is_on_its_way():
    """#65, negative: invalid state.
    Given a requested move to Seaview, and a third hospital has already approved sending 1 O- unit to
    CityCare General for this case  When Seaview confirms arrival
    Then the API answers 409 (the stock transfer must finish or be cancelled first) and the case stays put."""
    m = scenario()
    third = hospital("Third", lat="24.950000")
    blood_unit(third, "O-")
    stock = request_transfer(
        m.case.items.get(), supplier=third, quantity=1, actor=user(Role.NURSE, m.sending)
    )
    approve(stock, actor=user(Role.BLOOD_BANK, third))
    transfer_id = ask(m).json()["id"]

    res = act(m.receiving_doctor, transfer_id, "arrive")

    assert res.status_code == 409
    assert "still on its way" in res.json()["detail"]
    assert reload(m.case).hospital == m.sending


def test_TC_PTR_12_the_sending_hospital_cancels_with_a_reason():
    """#65 (cancel). Given a requested move
    When the sending doctor cancels without a reason, then with "Patient stabilised"
    Then the first answers 400, the second makes it "cancelled" with that reason; the case stays at
    CityCare General, and Seaview can no longer confirm arrival (409)."""
    m = scenario()
    transfer_id = ask(m).json()["id"]

    assert act(m.sending_doctor, transfer_id, "cancel").status_code == 400
    res = act(m.sending_doctor, transfer_id, "cancel", reason="Patient stabilised")

    assert (res.json()["status"], res.json()["reason"]) == ("cancelled", "Patient stabilised")
    assert reload(m.case).hospital == m.sending
    assert act(m.receiving_doctor, transfer_id, "arrive").status_code == 409


def test_TC_PTR_13_the_receiving_hospital_cannot_cancel_and_outsiders_cannot_see_it():
    """#65, negative. Given a requested move to Seaview
    When Seaview's doctor tries to cancel it, and a doctor at a third hospital tries to confirm arrival
    Then Seaview gets 403 and the outsider 404."""
    m = scenario()
    transfer_id = ask(m).json()["id"]
    outsider = client(user(Role.DOCTOR, hospital("Third", lat="24.950000")))

    assert act(m.receiving_doctor, transfer_id, "cancel", reason="No beds").status_code == 403
    assert act(outsider, transfer_id, "arrive").status_code == 404
    assert PatientTransfer.objects.get().status == "requested"
