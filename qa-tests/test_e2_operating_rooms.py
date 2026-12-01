"""QA tests: E2 Resource management, operating rooms.

Stories:  #28 Operating room registry · #29 Operating room scheduling
API:      GET  /api/operating-rooms/?capability=&status=&q=   rooms in the user's hospital
          POST /api/operating-rooms/                          register a room
          POST /api/operating-rooms/<id>/actions/             change a room's status
          POST /api/operating-rooms/bookings/                 book a time slot
          POST /api/operating-rooms/bookings/<id>/cancel/     cancel a booking
          GET  /api/operating-rooms/schedule/?date=YYYY-MM-DD the day view

Each test is one test case (TC-OR-xx): story, acceptance criterion, Given / When / Then.
"""

from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.core import clock
from apps.operating_rooms.models import OperatingRoom, OrBooking, OrStatus
from qa_support import audit_actions, client, client_as, hospital, operating_room, reload, user

pytestmark = pytest.mark.django_db

ROOMS = reverse("operating-room-list")
BOOKINGS = reverse("operating-room-bookings")
SCHEDULE = reverse("operating-room-schedule")


def tomorrow_at(hour, minute=0):
    """A local time tomorrow, so bookings are always in the future."""
    day = timezone.localtime(clock.now()) + timedelta(days=1)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def book(api, room, start, end, procedure="Appendectomy"):
    return api.post(
        BOOKINGS,
        {
            "roomId": room.pk,
            "startsAt": start.isoformat(),
            "endsAt": end.isoformat(),
            "procedure": procedure,
            "surgeon": "Dr Test",
        },
        format="json",
    )


def cancel(api, booking_id):
    return api.post(reverse("operating-room-booking-cancel", args=[booking_id]), format="json")


# ── #28 Operating room registry ───────────────────────────────────────────────────────────────────


def test_TC_OR_01_register_a_room_with_name_capabilities_and_status():
    """#28, AC "OR has name, capabilities (e.g. cardiac, trauma) and status".
    Given a nurse at a hospital  When they register "Cardiac theatre" with cardiac, trauma and cardiac again
    Then the API answers 201, the capabilities are stored once each and sorted, the status is "available",
    the room is at the nurse's hospital, and the registration is audit-logged."""
    h = hospital()

    res = client_as(Role.NURSE, h).post(
        ROOMS,
        {"name": "Cardiac theatre", "capabilities": ["trauma", "cardiac", "cardiac"], "location": "Block B"},
        format="json",
    )

    assert res.status_code == 201, res.content
    body = res.json()
    assert body["name"] == "Cardiac theatre"
    assert body["capabilities"] == ["cardiac", "trauma"]
    assert body["status"] == "available"
    room = OperatingRoom.objects.get(pk=body["id"])
    assert room.hospital == h
    assert audit_actions(room) == ["operatingroom.registered"]


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "OR 9", "capabilities": []},  # a room must be equipped for something
        {"name": "OR 9", "capabilities": ["space"]},  # unknown capability
        {"name": "or 1", "capabilities": ["general"]},  # "OR 1" already exists (names ignore case)
    ],
    ids=["no-capabilities", "unknown-capability", "duplicate-name"],
)
def test_TC_OR_02_invalid_rooms_are_refused(fields):
    """#28, negative: validation.
    Given "OR 1" exists  When a nurse registers a room with no capabilities, an unknown one, or the name
    "or 1"  Then the API answers 400 and no room is added."""
    h = hospital()
    operating_room(h, name="OR 1")

    res = client_as(Role.NURSE, h).post(ROOMS, fields, format="json")

    assert res.status_code == 400
    assert OperatingRoom.objects.count() == 1


def test_TC_OR_03_rooms_can_be_found_by_capability():
    """#28, "so that suitable rooms can be found".
    Given a cardiac room and a general room  When a doctor lists ?capability=cardiac
    Then only the cardiac room is returned."""
    h = hospital()
    cardiac = operating_room(h, capabilities=["cardiac", "trauma"])
    operating_room(h, capabilities=["general"])

    rows = client_as(Role.DOCTOR, h).get(ROOMS, {"capability": "cardiac"}).json()

    assert [row["id"] for row in rows] == [cardiac.pk]


def test_TC_OR_04_a_room_moves_through_a_case_and_cleaning():
    """#28 status. Given an available room  When a nurse starts a case, finishes it and finishes cleaning
    Then it goes in use, then cleaning, then available. A move that isn't allowed (finishing a case in an
    available room) answers 409."""
    h = hospital()
    room = operating_room(h)
    nurse = client_as(Role.NURSE, h)

    def act(action):
        return nurse.post(reverse("operating-room-action", args=[room.pk]), {"action": action}, format="json")

    assert act("startCase").json()["status"] == "inUse"
    assert act("finishCase").json()["status"] == "cleaning"
    assert act("finishCleaning").json()["status"] == "available"
    assert act("finishCase").status_code == 409
    assert reload(room).status == OrStatus.AVAILABLE


def test_TC_OR_05_doctors_cannot_register_rooms_and_other_hospitals_rooms_are_hidden():
    """Access table and own-hospital rule.
    Given a doctor at hospital A and a room at hospital B
    When the doctor registers a room, and a nurse at A changes B's room
    Then registering is refused (403: doctors only view rooms) and B's room answers 404."""
    a, b = hospital(), hospital()
    theirs = operating_room(b)

    doctor = client_as(Role.DOCTOR, a)
    assert doctor.post(ROOMS, {"name": "X", "capabilities": ["general"]}, format="json").status_code == 403

    nurse = client_as(Role.NURSE, a)
    url = reverse("operating-room-action", args=[theirs.pk])
    assert nurse.post(url, {"action": "startCase"}, format="json").status_code == 404


# ── #29 Operating room scheduling ─────────────────────────────────────────────────────────────────


def test_TC_OR_06_a_doctor_books_a_free_slot():
    """#29. Given an available room  When a doctor books 09:00 to 11:00 tomorrow
    Then the API answers 201 with the booking, and it is audit-logged."""
    h = hospital()
    room = operating_room(h)

    res = book(client_as(Role.DOCTOR, h), room, tomorrow_at(9), tomorrow_at(11))

    assert res.status_code == 201, res.content
    assert res.json()["roomId"] == room.pk
    assert audit_actions(OrBooking.objects.get()) == ["orbooking.created"]


@pytest.mark.parametrize(
    ("start", "end"),
    [((10, 0), (12, 0)), ((8, 0), (9, 30)), ((9, 30), (10, 30)), ((8, 0), (12, 0))],
    ids=["overlaps-end", "overlaps-start", "inside", "covers"],
)
def test_TC_OR_07_an_overlapping_booking_for_the_same_room_is_rejected(start, end):
    """#29, AC "Overlapping bookings for the same room are rejected".
    Given the room is booked 09:00 to 11:00  When another booking overlaps it in any way
    Then the API answers 400 saying when the room is taken, and only the first booking exists."""
    h = hospital()
    room = operating_room(h)
    doctor = client_as(Role.DOCTOR, h)
    book(doctor, room, tomorrow_at(9), tomorrow_at(11))

    res = book(doctor, room, tomorrow_at(*start), tomorrow_at(*end))

    assert res.status_code == 400
    assert "already booked" in res.json()["startsAt"][0]
    assert OrBooking.objects.count() == 1


def test_TC_OR_08_back_to_back_bookings_and_other_rooms_are_allowed():
    """#29, boundary. Given room 1 is booked 09:00 to 11:00
    When a booking starts at 11:00 in room 1, and another runs 09:00 to 11:00 in room 2
    Then both are accepted (201): a slot ending at 11:00 doesn't clash with one starting at 11:00."""
    h = hospital()
    room1, room2 = operating_room(h), operating_room(h)
    doctor = client_as(Role.DOCTOR, h)
    book(doctor, room1, tomorrow_at(9), tomorrow_at(11))

    assert book(doctor, room1, tomorrow_at(11), tomorrow_at(12)).status_code == 201
    assert book(doctor, room2, tomorrow_at(9), tomorrow_at(11)).status_code == 201


def test_TC_OR_09_invalid_times_are_refused():
    """#29, negative: validation.
    Given an available room  When a doctor books a slot that ends before it starts, lasts over 24 hours,
    or started yesterday  Then each is refused with 400 and nothing is booked."""
    h = hospital()
    room = operating_room(h)
    doctor = client_as(Role.DOCTOR, h)
    now = clock.now()

    assert book(doctor, room, tomorrow_at(11), tomorrow_at(9)).status_code == 400
    assert book(doctor, room, tomorrow_at(9), tomorrow_at(9) + timedelta(hours=25)).status_code == 400
    assert book(doctor, room, now - timedelta(days=1), now - timedelta(hours=20)).status_code == 400
    assert not OrBooking.objects.exists()


def test_TC_OR_10_an_out_of_service_room_cannot_be_booked():
    """#29, negative: invalid state. Given a room out of service  When a doctor books it
    Then the API answers 400 and nothing is booked."""
    h = hospital()
    room = operating_room(h, status=OrStatus.OUT_OF_SERVICE)

    res = book(client_as(Role.DOCTOR, h), room, tomorrow_at(9), tomorrow_at(10))

    assert res.status_code == 400
    assert "out of service" in res.json()["roomId"][0]


def test_TC_OR_11_cancelling_frees_the_slot_and_cannot_be_done_twice():
    """#29. Given a booking 09:00 to 11:00  When the doctor who made it cancels it
    Then it is cancelled (200), the same slot can be booked again, and cancelling again answers 409."""
    h = hospital()
    room = operating_room(h)
    doctor = client_as(Role.DOCTOR, h)
    first = book(doctor, room, tomorrow_at(9), tomorrow_at(11)).json()["id"]

    assert cancel(doctor, first).json()["status"] == "cancelled"
    assert book(doctor, room, tomorrow_at(9), tomorrow_at(11)).status_code == 201
    assert cancel(doctor, first).status_code == 409


def test_TC_OR_12_only_the_booker_or_theatre_coordinators_can_cancel():
    """#29, negative: wrong person.
    Given doctor 1 booked a slot  When doctor 2 (same hospital) tries to cancel it, then a nurse does
    Then doctor 2 is refused (403) and the nurse, who coordinates the theatres, succeeds (200)."""
    h = hospital()
    room = operating_room(h)
    booking = book(client_as(Role.DOCTOR, h), room, tomorrow_at(9), tomorrow_at(10)).json()["id"]

    assert cancel(client_as(Role.DOCTOR, h), booking).status_code == 403
    assert cancel(client_as(Role.NURSE, h), booking).status_code == 200


def test_TC_OR_13_another_hospitals_room_cannot_be_booked():
    """#29, negative: another hospital's record.
    Given a room at hospital B  When a doctor at hospital A books it  Then the API answers 404."""
    theirs = operating_room(hospital())

    res = book(client_as(Role.DOCTOR, hospital()), theirs, tomorrow_at(9), tomorrow_at(10))

    assert res.status_code == 404


def test_TC_OR_14_the_day_view_shows_bookings_per_room_in_time_order():
    """#29, AC "Day view shows bookings per room".
    Given room A has bookings at 14:00 and 08:00 tomorrow (and a cancelled one at 11:00), and room B has none
    When a nurse opens tomorrow's schedule
    Then both rooms are listed, room A's live bookings are in time order, and the cancelled one is
    left out."""
    h = hospital()
    room_a = operating_room(h, name="A theatre")
    operating_room(h, name="B theatre")
    doctor = client_as(Role.DOCTOR, h)
    book(doctor, room_a, tomorrow_at(14), tomorrow_at(15), procedure="Second")
    book(doctor, room_a, tomorrow_at(8), tomorrow_at(9), procedure="First")
    dropped = book(doctor, room_a, tomorrow_at(11), tomorrow_at(12), procedure="Dropped").json()["id"]
    cancel(doctor, dropped)

    day = tomorrow_at(8).date().isoformat()
    schedule = client_as(Role.NURSE, h).get(SCHEDULE, {"date": day}).json()

    assert schedule["date"] == day
    rooms = {room["name"]: room for room in schedule["rooms"]}
    assert [b["procedure"] for b in rooms["A theatre"]["bookings"]] == ["First", "Second"]
    assert rooms["B theatre"]["bookings"] == []


def test_TC_OR_15_the_day_view_refuses_a_bad_date_and_signed_out_users():
    """#29, negative. When the schedule is asked for date=31-12-2026, or by a signed-out visitor
    Then the API answers 400 for the date and refuses the visitor."""
    nurse = client_as(Role.NURSE, hospital())

    assert nurse.get(SCHEDULE, {"date": "31-12-2026"}).status_code == 400
    assert client().get(SCHEDULE).status_code in (401, 403)


def test_TC_OR_16_the_database_refuses_a_booking_that_ends_before_it_starts():
    """#29, AC "(DB constraint + test)": even code that skips the API can't save a broken booking.
    Given a room  When a booking ending before it starts is written straight to the database
    Then the database refuses it (IntegrityError)."""
    h = hospital()
    room = operating_room(h)

    with pytest.raises(IntegrityError), transaction.atomic():
        OrBooking.objects.create(
            room=room,
            starts_at=tomorrow_at(11),
            ends_at=tomorrow_at(9),
            procedure="Broken",
            booked_by=user(Role.DOCTOR, h),
        )


@pytest.mark.skipif(connection.vendor != "postgresql", reason="The no-overlap constraint is PostgreSQL only")
def test_TC_OR_17_the_database_refuses_overlapping_bookings():
    """#29, AC "Overlapping bookings ... rejected (DB constraint + test)". Runs in CI on PostgreSQL.
    Given a booking 09:00 to 11:00  When an overlapping one is written straight to the database
    Then the database's exclusion constraint refuses it."""
    h = hospital()
    room = operating_room(h)
    doctor = user(Role.DOCTOR, h)
    OrBooking.objects.create(
        room=room, starts_at=tomorrow_at(9), ends_at=tomorrow_at(11), procedure="One", booked_by=doctor
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        OrBooking.objects.create(
            room=room, starts_at=tomorrow_at(10), ends_at=tomorrow_at(12), procedure="Two", booked_by=doctor
        )
