---
paths:
  - "tests/**"
---

# Tests

- pytest with `asyncio_mode = auto`: no `@pytest.mark.asyncio` needed.
- Coordinator tests bypass `__init__`. A new `self.x` in `PvExcessCoordinator.__init__` must also be set in `coordinator_factory` (`tests/conftest.py`) and `_make_coordinator` (`tests/test_init.py`). `test_factory_drift.py` names what is missing.
- Test decisions on `Optimizer` directly with `PowerState`, `ApplianceConfig` and `ApplianceState`; mock HA only for coordinator and entity tests.
- Pass fixed datetimes to time-dependent logic, not `datetime.now()`.
- A bug fix starts with a test that fails without it. Never loosen an existing assertion to get green without saying so.
