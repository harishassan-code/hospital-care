"""Fixtures every QA test gets automatically. They mirror backend/conftest.py, so each test starts from the
same clean state as the developers' tests: no cached sign-in failures, no sign-in rate limits, and the city
clock read afresh (with the simulation off, the city clock is the real clock)."""

import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def fresh_cache():
    """Failed sign-in counts live in the cache; every test starts with none."""
    cache.clear()


@pytest.fixture(autouse=True)
def sign_in_limits_off(settings):
    """Rate limits on sign-in are off, so tests that call the API many times aren't cut off."""
    settings.AUTH_THROTTLE_RATES = {}


@pytest.fixture(autouse=True)
def fresh_clock():
    """The city clock caches its state for a second; every test reads it afresh."""
    from apps.core import clock

    clock.forget()
    yield
    clock.forget()
