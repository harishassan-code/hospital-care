"""Test data for the QA suite: small factories that build synthetic hospitals, staff and resources, and a
signed-in API client for any user. All data is made up (no real people), as the project's test data rule says.

Every test calls these instead of the seed command, so each test builds exactly what it needs and nothing
else, and can't be broken by a change to the demo data."""

import itertools
from datetime import timedelta

from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.ambulances.models import Ambulance, AmbulanceStatus
from apps.audit.models import AuditLog
from apps.blood.models import BloodUnit, Donor, UnitStatus
from apps.core import clock
from apps.emergencies.models import EmergencyRequest, RequestItem
from apps.equipment.models import Equipment, EquipmentStatus
from apps.hospitals.models import Bed, BedStatus, Hospital, Ward
from apps.operating_rooms.models import OperatingRoom, OrStatus

PASSWORD = "Strong-pass-123"
_n = itertools.count(1)  # a running number, so every name, tag and id in a test is unique


# ── People and places ─────────────────────────────────────────────────────────────────────────────


def hospital(name=None, *, lat="24.860700", lon="67.001100"):
    """A hospital in Karachi. Two hospitals made with different coordinates are a few km apart."""
    return Hospital.objects.create(
        name=name or f"QA Hospital {next(_n)}", address="Karachi", latitude=lat, longitude=lon
    )


def user(role, at=None):
    """A staff member (or patient) with `role`, working at hospital `at` (None: no hospital)."""
    email = f"qa-{role.lower()}-{next(_n)}@example.com"
    return User.objects.create_user(username=email, email=email, password=PASSWORD, role=role, hospital=at)


def client(person=None):
    """An API client signed in as `person`. With no person, a signed-out visitor."""
    api = APIClient()
    if person is not None:
        api.force_authenticate(person)
    return api


def client_as(role, at=None):
    """Shortcut: a signed-in client for a new user with `role` at hospital `at`."""
    return client(user(role, at))


# ── Resources ─────────────────────────────────────────────────────────────────────────────────────


def ward(at, name="ICU"):
    return Ward.objects.create(code=f"qa-ward-{next(_n)}", hospital=at, name=name, kind="Intensive care")


def bed(in_ward, status=BedStatus.FREE, bed_type="icu", label=None):
    return Bed.objects.create(
        ward=in_ward, label=label or f"QA-{next(_n):03d}", bed_type=bed_type, status=status
    )


def blood_unit(at, group="O-", component="redCells", status=UnitStatus.AVAILABLE, expires_in_days=30.0):
    now = clock.now()
    return BloodUnit.objects.create(
        donation_number=f"QA-DN-{next(_n):05d}",
        hospital=at,
        group=group,
        component=component,
        collected_at=now - timedelta(days=5),
        expires_at=now + timedelta(days=expires_in_days),
        status=status,
        location="Blood fridge 1",
    )


def donor(at, group="O-", name="Test Donor"):
    return Donor.objects.create(code=f"DNR-{next(_n):05d}", hospital=at, full_name=name, blood_group=group)


def equipment(at, kind="ventilator", status=EquipmentStatus.AVAILABLE):
    return Equipment.objects.create(
        hospital=at,
        identifier=f"QA-VENT-{next(_n):03d}",
        equipment_type=kind,
        location="ICU bay 1",
        status=status,
    )


def operating_room(at, capabilities=("general",), status=OrStatus.AVAILABLE, name=None):
    return OperatingRoom.objects.create(
        hospital=at,
        name=name or f"QA OR {next(_n)}",
        capabilities=list(capabilities),
        location="Block A",
        status=status,
    )


def ambulance(at, kind="advanced", status=AmbulanceStatus.AVAILABLE):
    return Ambulance.objects.create(
        hospital=at, identifier=f"QA-AMB-{next(_n):02d}", type=kind, status=status
    )


# ── Emergency cases (what transfers are for) ──────────────────────────────────────────────────────


def emergency_case(at, *, severity="high", status="open", **need):
    """An open emergency case at hospital `at` with one need, e.g.
    emergency_case(h, resource_type="blood", blood_group="O-", component="redCells", quantity=2)."""
    case = EmergencyRequest.objects.create(
        reference=f"EC-QA-{next(_n):04d}", severity=severity, status=status, hospital=at
    )
    RequestItem.objects.create(request=case, **{"fulfilled": 0, **need})
    return case


def blood_need(group="O-", quantity=2):
    return {"resource_type": "blood", "blood_group": group, "component": "redCells", "quantity": quantity}


def ventilator_need(quantity=1):
    return {"resource_type": "equipment", "equipment_type": "ventilator", "quantity": quantity}


# ── Checks ────────────────────────────────────────────────────────────────────────────────────────


def audit_actions(target):
    """The audit-log actions recorded against one object, oldest first, e.g. ["bloodunit.registered"]."""
    return list(
        AuditLog.objects.filter(target_type=target._meta.label_lower, target_id=str(target.pk))
        .order_by("id")
        .values_list("action", flat=True)
    )


def reload(obj):
    """The object as it is in the database now."""
    return type(obj).objects.get(pk=obj.pk)


STAFF_ROLES = [Role.ADMIN, Role.DOCTOR, Role.NURSE, Role.BLOOD_BANK, Role.PHARMACIST]
