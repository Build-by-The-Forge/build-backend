"""Migration 0033 on real PostgreSQL: only a personal first scope may lower
nothing."""

import pytest

from pg_smoke.test_migration_0030 import REFUSED, _world
from pg_smoke.test_migration_0031 import _assignment

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_a_first_personal_scope_may_lower_nothing():
    w = await _world()
    await _assignment(w, version=1, scope="personal", lowers=False)
    await _assignment(w, version=2, scope="personal", lowers=True)


@pytest.mark.parametrize(("version", "scope"), [(2, "personal"), (1, "unknown")])
async def test_anything_else_below_institutional_is_still_a_lowering(version, scope):
    w = await _world()
    with pytest.raises(REFUSED):
        await _assignment(w, version=version, scope=scope, lowers=False)
