"""Heliotis C4 camera support.

**Qt-independent backend, exercised against a fake Harvester.** Nothing here
imports Harvesters, GenICam or Qt, so the main application still starts on a
machine without the vendor runtime.

Layout:

    models.py     configuration, timing plan, acquisition packets
    timing.py     the exposure/frequency arithmetic, as pure functions
    intensity.py  the intensity-mode node sequence
    lockin.py     the separate lock-in node sequence (stage 3, milestone 1)
    session.py    the SDK owner: connect, configure, acquire, stop, close
    fake.py       a fake Harvester/camera used by the tests and the simulator
    sim.py        a stand-in backend the UI can run without hardware

The intensity path passed lab acceptance. The lock-in profile's payload layout
has not been validated on camera hardware yet. The PySide6 window lives in
``ui/pages/heliotis_page.py``.
"""

from __future__ import annotations

from core.heliotis.lockin import LockInStrategy
from core.heliotis.models import (
    AcquisitionPacket,
    IntensityConfig,
    LockInConfig,
    LockInOffsetMap,
    LockInOffsetSample,
    LockInPacket,
    TimingPlan,
    CameraError,
    CameraStopError,
)
from core.heliotis.session import CameraSession
from core.heliotis.sim import SimulatedSession

__all__ = [
    "AcquisitionPacket",
    "IntensityConfig",
    "LockInConfig",
    "LockInOffsetMap",
    "LockInOffsetSample",
    "LockInPacket",
    "LockInStrategy",
    "TimingPlan",
    "CameraError",
    "CameraStopError",
    "CameraSession",
    "SimulatedSession",
]
