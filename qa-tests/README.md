# QA acceptance tests: E2, E3 and E6

Automated acceptance tests for one third of CityCare's modules, written from each story's acceptance criteria
(assignment §5.3). They test the real Django backend through its REST API, as the frontend uses it.

| File | Epic / module | Stories | Test cases |
|---|---|---|---|
| `test_e2_beds.py` | E2 Beds | #23 Bed registry, #24 Bed availability, #25 Capacity monitoring | TC-BED-01 to 14 |
| `test_e2_equipment.py` | E2 Equipment | #26 Equipment registry, #27 Operational status | TC-EQP-01 to 12 |
| `test_e2_operating_rooms.py` | E2 Operating rooms | #28 OR registry, #29 OR scheduling | TC-OR-01 to 17 |
| `test_e3_blood_units.py` | E3 Blood units | #17 Registration, #18 Collection and testing, #19 Expiry and stock | TC-BLD-01 to 19 |
| `test_e3_donors.py` | E3 Donors | #20 Donor registration, #21 Eligibility, #22 Appointments | TC-DNR-01 to 15 |
| `test_e6_transfers.py` | E6 Transfers | #47 Transfer request, #48 Tracking, #49 Delivery confirmation | TC-TRF-01 to 15 |
| `test_e6_ambulances.py` | E6 Ambulances | #50 Ambulance registry, #51 Dispatch and trip tracking | TC-AMB-01 to 14 |
| `test_e6_patient_transfer.py` | E6 Patient transfer | #63 Need check, #64 Destination, #65 Completion | TC-PTR-01 to 13 |

**119 test cases, 152 test runs** (some cases run once per input, e.g. once per role). Supporting files:
`qa_support.py` builds synthetic test data, `conftest.py` resets shared state before each test, and
`pytest.ini` points pytest at the backend.

## How each test is written

Each test function is one test case, named after its id, e.g. `test_TC_OR_07_an_overlapping_booking_...`.
Its docstring gives the story, the acceptance criterion (AC) it checks, and the case as **Given / When / Then**.
Besides the happy path, each module has the negative cases §5.3 asks for:

- **Wrong role:** e.g. a doctor tries to register equipment (403), a nurse opens the blood bank (403).
- **Another hospital's record:** e.g. a nurse changes another hospital's bed (404, as if it didn't exist).
- **Invalid state:** e.g. dispatching a transfer before it is approved (409), booking an out-of-service room.
- **Bad input:** e.g. expiry before collection, a booking that ends before it starts (400).

## Run them

From the repository root, once:

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r backend/requirements-dev.txt     # macOS/Linux: .venv/bin/python
```

Then:

```bash
cd qa-tests
../.venv/Scripts/python -m pytest -v                 # all of them
../.venv/Scripts/python -m pytest -v test_e3_donors.py   # one module
../.venv/Scripts/python -m pytest -v -k TC_TRF_13         # one test case
```

They use SQLite locally, with no Docker needed. `TC-OR-17` checks a PostgreSQL-only database constraint, so it
is skipped on SQLite and runs in CI on PostgreSQL.

## Do the tests catch bugs?

To check, we planted a bug in the backend, ran the tests, then put the code back:

| Bug planted | Caught by |
|---|---|
| OR overlap check broken | TC-OR-07 |
| A blood unit released after its first screening test | TC-BLD-07 |
| Any hospital can approve a transfer | TC-TRF-05 |
| Bed board shows every hospital's beds | TC-BED-14 |
