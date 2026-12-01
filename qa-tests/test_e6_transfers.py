"""QA tests: E6 Transfers and logistics, inter-hospital transfers.

Stories:  #47 Inter-hospital transfer request · #48 Transfer tracking · #49 Delivery confirmation
API:      GET/POST /api/transfers/                      list / ask another hospital for stock
          GET      /api/transfers/<id>/                 one transfer with its history
          POST     /api/transfers/<id>/actions/         {"action": "approve" | "reject" | "dispatch" |
                                                         "startTransit" | "deliver" | "cancel", "reason"?}

The scenario in every test: an emergency case at CityCare General (the receiver) needs 2 units of O- red
cells. It has none, so its nurse asks Seaview (the supplier), which has 2. Seaview's blood bank answers and
ships; CityCare General's blood bank confirms receipt.

Lifecycle: requested -> approved -> dispatched -> in transit -> delivered (or rejected / cancelled).
Each test is one test case (TC-TRF-xx): story, acceptance criterion, Given / When / Then.
"""

from dataclasses import dataclass

import pytest
from django.urls import reverse

from apps.accounts.models import Role
from apps.blood.models import UnitStatus
from apps.resources.services import change_status
from apps.transfers.models import Transfer, TransferStatus
from qa_support import audit_actions, blood_need, blood_unit, client, emergency_case, hospital, reload, user

pytestmark = pytest.mark.django_db

LIST = reverse("transfer-list")


@dataclass
class Scenario:
    receiver: object  # CityCare General: the case's hospital
    supplier: object  # Seaview: has the blood
    case: object
    item: object  # the case's need: 2 x O- red cells
    units: list  # Seaview's 2 O- units
    nurse: object  # API client: nurse at the receiver, asks and cancels
    supplier_bank: object  # API client: blood bank at the supplier, approves, rejects, ships
    receiver_bank: object  # API client: blood bank at the receiver, confirms receipt


@pytest.fixture
def s():
    receiver = hospital("CityCare General")
    supplier = hospital("Seaview", lat="24.810000", lon="67.030000")
    case = emergency_case(receiver, severity="critical", **blood_need("O-", quantity=2))
    return Scenario(
        receiver=receiver,
        supplier=supplier,
        case=case,
        item=case.items.get(),
        units=[blood_unit(supplier, "O-"), blood_unit(supplier, "O-")],
        nurse=client(user(Role.NURSE, receiver)),
        supplier_bank=client(user(Role.BLOOD_BANK, supplier)),
        receiver_bank=client(user(Role.BLOOD_BANK, receiver)),
    )


def ask(s, quantity=2, supplier=None):
    supplier_id = (supplier or s.supplier).pk
    return s.nurse.post(
        LIST, {"itemId": s.item.pk, "supplierId": supplier_id, "quantity": quantity}, format="json"
    )


def act(api, transfer_id, action, reason=""):
    url = reverse("transfer-action", args=[transfer_id])
    return api.post(url, {"action": action, "reason": reason}, format="json")


def unit_statuses(s):
    return [reload(u).status for u in s.units]


def walk_to(s, status):
    """A transfer moved to `status` through the API, one real step at a time. Returns its id."""
    transfer_id = ask(s).json()["id"]
    for action, reached in [
        ("approve", "approved"),
        ("dispatch", "dispatched"),
        ("startTransit", "inTransit"),
    ]:
        if status == "requested":
            break
        assert act(s.supplier_bank, transfer_id, action).status_code == 200
        if status == reached:
            break
    return transfer_id


# ── #47 Inter-hospital transfer request ───────────────────────────────────────────────────────────


def test_TC_TRF_01_a_hospital_asks_another_for_stock_and_nothing_is_reserved_yet(s):
    """#47. Given the case needs 2 O- units and Seaview has 2
    When the nurse at CityCare General asks Seaview for 2
    Then the API answers 201 with a "requested" transfer from Seaview to CityCare General, Seaview's units
    are still available (the supplier keeps control until it answers), and the request is audit-logged."""
    res = ask(s)

    assert res.status_code == 201, res.content
    body = res.json()
    assert body["status"] == "requested"
    assert (body["supplier"]["name"], body["receiver"]["name"], body["quantity"]) == (
        "Seaview",
        "CityCare General",
        2,
    )
    assert unit_statuses(s) == ["available", "available"]
    assert audit_actions(Transfer.objects.get()) == ["transfer.requested"]


def test_TC_TRF_02_invalid_requests_are_refused(s):
    """#47, negative: validation.
    When the nurse asks their own hospital, asks for 3 when only 2 are needed, or asks for 0
    Then each answers 400 and no transfer is created."""
    assert ask(s, supplier=s.receiver).status_code == 400  # can't supply yourself
    assert ask(s, quantity=3).status_code == 400  # more than the need
    assert ask(s, quantity=0).status_code == 400
    assert not Transfer.objects.exists()


def test_TC_TRF_03_the_supplier_approves_and_the_units_are_reserved(s):
    """#47, AC "Approval reserves the units".
    Given a requested transfer  When Seaview's blood bank approves it
    Then it is "approved", 2 units are held for it, and both of Seaview's units are now reserved."""
    transfer_id = ask(s).json()["id"]

    res = act(s.supplier_bank, transfer_id, "approve")

    assert res.status_code == 200, res.content
    assert res.json()["status"] == "approved"
    assert res.json()["approved"] == 2
    assert unit_statuses(s) == ["reserved", "reserved"]


def test_TC_TRF_04_the_supplier_rejects_with_a_reason_and_nothing_is_reserved(s):
    """#47, AC "Supplier can approve or reject with reason".
    Given a requested transfer  When Seaview rejects it without a reason, then with "Needed for our own ICU"
    Then the first answers 400 and changes nothing; the second makes it "rejected" with that reason,
    and Seaview's units stay available."""
    transfer_id = ask(s).json()["id"]

    assert act(s.supplier_bank, transfer_id, "reject").status_code == 400
    assert Transfer.objects.get().status == "requested"

    res = act(s.supplier_bank, transfer_id, "reject", reason="Needed for our own ICU")

    assert (res.json()["status"], res.json()["reason"]) == ("rejected", "Needed for our own ICU")
    assert unit_statuses(s) == ["available", "available"]


def test_TC_TRF_05_only_the_supplier_can_answer_a_request(s):
    """#47, negative: wrong hospital. "Suppliers keep control".
    Given a requested transfer  When the receiving hospital's blood bank tries to approve it
    Then the API answers 403 and the transfer stays requested."""
    transfer_id = ask(s).json()["id"]

    assert act(s.receiver_bank, transfer_id, "approve").status_code == 403
    assert Transfer.objects.get().status == "requested"


def test_TC_TRF_06_cancelling_an_approved_transfer_releases_the_units(s):
    """#47, AC "rejection releases them" (the requester's cancel does the same for an approved transfer).
    Given an approved transfer holding Seaview's 2 units  When the requesting nurse cancels it
    Then it is "cancelled" and both units are available at Seaview again."""
    transfer_id = walk_to(s, "approved")
    assert unit_statuses(s) == ["reserved", "reserved"]

    res = act(s.nurse, transfer_id, "cancel", reason="Patient stabilised")

    assert res.json()["status"] == "cancelled"
    assert unit_statuses(s) == ["available", "available"]


def test_TC_TRF_07_a_third_hospital_cannot_see_or_touch_the_transfer(s):
    """Negative: another hospital's record.
    Given a transfer between CityCare General and Seaview  When blood bank staff at a third hospital list
    transfers, open it and try to approve it  Then the list is empty and the rest answer 404."""
    transfer_id = ask(s).json()["id"]
    outsider = client(user(Role.BLOOD_BANK, hospital("Third")))

    assert outsider.get(LIST).json() == []
    assert outsider.get(reverse("transfer-detail", args=[transfer_id])).status_code == 404
    assert act(outsider, transfer_id, "approve").status_code == 404


def test_TC_TRF_08_pharmacists_have_no_transfer_access(s):
    """Access table: pharmacists have no transfers module.
    When a pharmacist at the receiving hospital lists transfers  Then the API answers 403."""
    pharmacist = client(user(Role.PHARMACIST, s.receiver))

    assert pharmacist.get(LIST).status_code == 403


# ── #48 Transfer tracking ─────────────────────────────────────────────────────────────────────────


def test_TC_TRF_09_states_cover_the_required_set():
    """#48, AC "States: requested, approved, dispatched, in transit, delivered, rejected, cancelled".
    Given the transfer model  When we list its states  Then exactly those seven are there."""
    assert set(TransferStatus.values) == {
        "requested",
        "approved",
        "dispatched",
        "inTransit",
        "delivered",
        "rejected",
        "cancelled",
    }


def test_TC_TRF_10_both_hospitals_see_the_status_history_with_timestamps(s):
    """#48, AC "Status history with timestamps" and "As both hospitals, I want to see transfer status".
    Given a transfer taken all the way to delivered
    When the supplier and the receiver each open it
    Then both see the same history: request, approve, dispatch, startTransit, deliver, each with its
    from/to status, who did it and a timestamp, in time order."""
    transfer_id = walk_to(s, "inTransit")
    act(s.receiver_bank, transfer_id, "deliver")

    seen_by_supplier = s.supplier_bank.get(reverse("transfer-detail", args=[transfer_id])).json()
    seen_by_receiver = s.receiver_bank.get(reverse("transfer-detail", args=[transfer_id])).json()

    history = seen_by_receiver["history"]
    assert [(h["fromStatus"], h["toStatus"], h["action"]) for h in history] == [
        ("", "requested", "request"),
        ("requested", "approved", "approve"),
        ("approved", "dispatched", "dispatch"),
        ("dispatched", "inTransit", "startTransit"),
        ("inTransit", "delivered", "deliver"),
    ]
    assert all(h["at"] and h["actor"] for h in history)
    assert [h["at"] for h in history] == sorted(h["at"] for h in history)
    assert seen_by_supplier["history"] == history


def test_TC_TRF_11_steps_cannot_be_skipped_and_finished_transfers_are_final(s):
    """#48, negative: invalid state.
    Given a requested transfer  When Seaview tries to dispatch it before approving it
    Then the API answers 409. Given a delivered transfer  When the nurse tries to cancel it
    Then the API answers 409 as well: delivered, rejected and cancelled are final."""
    transfer_id = ask(s).json()["id"]
    assert act(s.supplier_bank, transfer_id, "dispatch").status_code == 409

    act(s.supplier_bank, transfer_id, "approve")
    act(s.supplier_bank, transfer_id, "dispatch")
    act(s.receiver_bank, transfer_id, "deliver")
    assert act(s.nurse, transfer_id, "cancel", reason="Too late").status_code == 409
    assert Transfer.objects.get().status == "delivered"


def test_TC_TRF_12_each_side_sees_it_in_its_own_direction(s):
    """#48. Given a transfer from Seaview to CityCare General
    When each side filters the list by direction
    Then it is "incoming" (asked of us) for Seaview and "outgoing" (we asked) for CityCare General."""
    transfer_id = ask(s).json()["id"]

    def ids(api, direction):
        return [t["id"] for t in api.get(LIST, {"direction": direction}).json()]

    assert ids(s.supplier_bank, "incoming") == [transfer_id]
    assert ids(s.supplier_bank, "outgoing") == []
    assert ids(s.nurse, "outgoing") == [transfer_id]
    assert ids(s.nurse, "incoming") == []


# ── #49 Delivery confirmation ─────────────────────────────────────────────────────────────────────


def test_TC_TRF_13_receipt_moves_the_units_to_the_receiver_and_fulfils_the_case(s):
    """#49, AC "Receipt moves units to receiver inventory in one transaction" and "Request fulfilment
    recalculated".
    Given a transfer in transit  When CityCare General's blood bank confirms receipt
    Then it is "delivered", both units now belong to CityCare General and are issued to the case,
    the need shows 2 of 2 fulfilled, the case is "fulfilled", and each unit's move is audit-logged."""
    transfer_id = walk_to(s, "inTransit")

    res = act(s.receiver_bank, transfer_id, "deliver")

    assert res.status_code == 200, res.content
    assert res.json()["status"] == "delivered"
    for unit in s.units:
        unit = reload(unit)
        assert unit.hospital == s.receiver
        assert unit.status == UnitStatus.ISSUED
        assert "bloodunit.transferred" in audit_actions(unit)
    assert reload(s.item).fulfilled == 2
    assert reload(s.case).status == "fulfilled"


def test_TC_TRF_14_if_one_unit_fails_on_the_way_the_whole_receipt_is_undone(s):
    """#49, AC "in one transaction": all or nothing.
    Given a transfer in transit, and one of its two units expired on the road
    When CityCare General confirms receipt
    Then the API answers 409, and nothing moved: both units are still Seaview's, the need has 0 fulfilled,
    and the transfer is still in transit."""
    transfer_id = walk_to(s, "inTransit")
    change_status(reload(s.units[1]), "expire", actor=None, reason="Cold chain broken", held_ok=True)

    res = act(s.receiver_bank, transfer_id, "deliver")

    assert res.status_code == 409
    assert [reload(u).hospital for u in s.units] == [s.supplier, s.supplier]
    assert reload(s.item).fulfilled == 0
    assert Transfer.objects.get().status == "inTransit"


def test_TC_TRF_15_only_the_receiving_hospital_confirms_receipt(s):
    """#49, negative: wrong hospital.
    Given a transfer in transit  When Seaview (the supplier) tries to confirm receipt itself
    Then the API answers 403 and the units stay at Seaview."""
    transfer_id = walk_to(s, "inTransit")

    assert act(s.supplier_bank, transfer_id, "deliver").status_code == 403
    assert [reload(u).hospital for u in s.units] == [s.supplier, s.supplier]
