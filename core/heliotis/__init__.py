"""Heliotis C4 camera support.

**Stage 1 of the integration plan in the handoff report: the Qt-independent
backend, exercised against a fake Harvester.** Nothing here imports Harvesters,
GenICam or Qt, so the main application still starts on a machine without the
vendor runtime.

Layout:

    models.py     configuration, timing plan, acquisition packet
    timing.py     the exposure/frequency arithmetic, as pure functions
    intensity.py  the intensity-mode node sequence
    session.py    the SDK owner: connect, configure, acquire, stop, close
    fake.py       a fake Harvester/camera used by the tests and the simulator
    sim.py        a stand-in backend the UI can run without hardware

Deliberately **not** here yet: the real Harvester adapter, the lock-in strategy,
the PySide6 page and the device-window registration. Those need the lab
environment or a later stage.
"""

from __future__ import annotations

from core.heliotis.models import (
    AcquisitionPacket,
    IntensityConfig,
    TimingPlan,
    CameraError,
)
from core.heliotis.session import CameraSession
from core.heliotis.sim import SimulatedSession

__all__ = [
    "AcquisitionPacket",
    "IntensityConfig",
    "TimingPlan",
    "CameraError",
    "CameraSession",
    "SimulatedSession",
]
