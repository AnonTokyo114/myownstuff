"""A session that needs no vendor SDK.

Wraps ``CameraSession`` with the fake Harvester so the UI can be built and
demoed on a machine without Harvesters or a camera. The public surface is the
same, so the page does not branch on which one it holds.
"""

from __future__ import annotations

import os

from core.heliotis.fake import FakeHarvester
from core.heliotis.models import IntensityConfig, LockInConfig
from core.heliotis.session import CTI_ENV_VAR, CameraSession

#: Pretend a producer file exists so the environment check passes.
SIMULATED_CTI = "<simulated>"


class SimulatedSession:
    """``CameraSession`` backed by ``FakeHarvester``."""

    def __init__(self, *, height: int = 64, width: int = 80,
                 seed: int = 1234) -> None:
        self._height = height
        self._width = width
        self._seed = seed
        self._session = self._build()

    def _build(self) -> CameraSession:
        def factory():
            return FakeHarvester(height=self._height, width=self._width,
                                 seed=self._seed)

        return CameraSession(factory, connect_retries=1)

    # ---- same surface as CameraSession --------------------------------
    @property
    def state(self):
        return self._session.state

    @property
    def config(self) -> IntensityConfig | LockInConfig | None:
        return self._session.config

    @property
    def mode(self) -> str | None:
        return self._session.mode

    @property
    def session_revision(self) -> int:
        return self._session.session_revision

    @property
    def last_error(self) -> str | None:
        return self._session.last_error

    def status(self) -> dict:
        status = self._session.status()
        status["simulated"] = True
        return status

    def connect(self, config: IntensityConfig | LockInConfig | None = None
                ) -> None:
        previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, SIMULATED_CTI)
        try:
            self._session.connect(config)
        finally:
            if previous is None and os.environ.get(CTI_ENV_VAR) == \
                    SIMULATED_CTI:
                # Leave the environment as we found it; the real backend
                # needs the genuine path.
                os.environ.pop(CTI_ENV_VAR, None)

    def configure(self, config: IntensityConfig | LockInConfig):
        return self._session.configure(config)

    def plan_for(self, config: IntensityConfig | LockInConfig):
        return self._session.plan_for(config)

    def acquire_once(self):
        return self._session.acquire_once()

    # ---- lock-in offset (same surface as CameraSession) ---------------
    def set_offset_correction_enabled(self, enabled: bool) -> bool:
        return self._session.set_offset_correction_enabled(enabled)

    def begin_offset_acquisition(self, attempts: int = 10) -> dict:
        return self._session.begin_offset_acquisition(attempts)

    def acquire_offset_sample(self):
        return self._session.acquire_offset_sample()

    def finish_offset_acquisition(self, i_sum=None, q_sum=None,
                                  successful_captures: int = 0,
                                  attempted_captures: int = 0):
        return self._session.finish_offset_acquisition(
            i_sum, q_sum, successful_captures, attempted_captures)

    def abort_offset_acquisition(self) -> None:
        self._session.abort_offset_acquisition()

    def stop(self) -> None:
        self._session.stop()

    def close(self) -> None:
        self._session.close()

    @property
    def camera(self):
        """The fake camera, for tests that want to inject a failure."""
        return self._session._camera                # noqa: SLF001

    def __enter__(self) -> "SimulatedSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
