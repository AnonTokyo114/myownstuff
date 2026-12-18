"""A fake Harvester and camera.

Enough of the real API for the session to run end to end without the vendor SDK
or a physical camera: a node map with attribute access, ``create``, ``start``,
``fetch`` returning a buffer of ``uint16`` components, ``stop`` and ``destroy``.

The tests use this directly. ``sim.py`` wraps it behind the same interface the
real backend offers, so the UI can be developed without hardware.
"""

from __future__ import annotations

import numpy as np

#: Rows and columns the fake sensor reports.
DEFAULT_HEIGHT = 64
DEFAULT_WIDTH = 80


class FakeNode:
    """One GenICam node: ``.value`` and, for commands, ``.execute()``."""

    def __init__(self, value=None) -> None:
        self.value = value
        self.execute_count = 0

    def execute(self) -> None:
        """Command nodes (e.g. TriggerSoftware) record executions."""
        self.execute_count += 1


class FakeNodeMap:
    """Attribute access creates nodes on demand, like a real node map.

    Real GenICam raises for an unknown feature; creating on demand keeps the
    fake permissive so a strategy that touches a new register does not break the
    simulation. The tests assert on the values, not on the access pattern.
    """

    def __init__(self) -> None:
        self.__dict__["_nodes"] = {}

    def __getattr__(self, name: str) -> FakeNode:
        nodes = self.__dict__["_nodes"]
        if name not in nodes:
            nodes[name] = FakeNode()
        return nodes[name]

    def known(self, name: str) -> bool:
        return name in self.__dict__["_nodes"]

    def value_of(self, name: str, default=None):
        node = self.__dict__["_nodes"].get(name)
        return default if node is None else node.value

    def reset(self) -> None:
        self.__dict__["_nodes"] = {}


class FakeComponent:
    def __init__(self, data: np.ndarray) -> None:
        self.data = data


class FakePayload:
    def __init__(self, components) -> None:
        self.components = list(components)


class FakeBuffer:
    def __init__(self, payload: FakePayload) -> None:
        self.payload = payload

    def __enter__(self) -> "FakeBuffer":
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class FakeRemoteDevice:
    def __init__(self, node_map: FakeNodeMap) -> None:
        self.node_map = node_map


class FakeCamera:
    """A camera that produces deterministic frames."""

    def __init__(self, height: int = DEFAULT_HEIGHT,
                 width: int = DEFAULT_WIDTH, seed: int = 1234,
                 n_frames: int = 4) -> None:
        self.node_map = FakeNodeMap()
        self.node_map.Height.value = height
        self.node_map.Width.value = width
        # 帧数由**节点**决定，和真实相机一样。独立字段会让"配置 8 帧、
        # 只生成 4 帧"成为默认行为，而不是一次注入的故障。
        self.node_map.AcquisitionBurstFrameCount.value = max(4, n_frames)
        # Internal signal-generator defaults, used by offset calibration
        # (save/restore SignalGeneratorModulationMode) and its LED readback.
        self.node_map.SignalGeneratorModulationMode.value = "On"
        self.node_map.SignalGeneratorAmplitude.value = 50.0
        self.node_map.SignalGeneratorOffset.value = 0.0
        self.node_map.SignalGeneratorFrequency.value = 10000.0
        self.node_map.LightControllerSource.value = "SignalGenerator"
        self.remote_device = FakeRemoteDevice(self.node_map)
        self._rng = np.random.default_rng(seed)
        self._height = height
        self._width = width
        self.started = False
        self.destroyed = False
        #: Harvesters exposes is_acquiring(), not a ``started`` attribute.
        self._acquiring = False
        #: When True, ``fetch`` returns 1-D components like the real SDK.
        self.flat_components = False
        #: Set to raise on the next fetch, to exercise the error paths.
        self.fail_next_fetch: str | None = None
        #: Set to raise from start() *after* the stream has started, like
        #: the SDK starting the stream and then failing a command.
        self.fail_start: str | None = None
        #: Set to raise from stop(), to exercise the cleanup path.
        self.fail_stop: str | None = None
        #: Set to raise from drain(), to exercise the cleanup path.
        self.fail_drain: str | None = None
        #: When set, fetch produces this many **logical frames** instead of
        #: the node's value (so 2 * this many planes). A deliberate mismatch
        #: for testing the payload check.
        self.override_frame_count: int | None = None
        #: When set, fetch produces exactly this many raw planes, ignoring the
        #: 2-channel layout — a deliberate malformed payload.
        self.override_component_count: int | None = None
        #: Every fetch records how many times it was called.
        self.fetch_count = 0
        self.start_count = 0
        self.stop_count = 0
        #: Frames buffered before a configuration change. A real producer
        #: keeps a FIFO; ``drain()`` is what clears it. Left alone, the first
        #: fetch after reconfiguring returns these and they get labelled with
        #: the new settings.
        self.stale_frames: list = []
        #: Records that drain() was called.
        self.drain_count = 0

    # ---- SDK surface --------------------------------------------------
    def start(self) -> None:
        if self.destroyed:
            raise RuntimeError("camera destroyed")
        self.start_count += 1
        self.started = True
        self._acquiring = True
        if self.fail_start is not None:
            message = self.fail_start
            self.fail_start = None
            raise RuntimeError(message)

    def is_acquiring(self) -> bool:
        return self._acquiring

    def stop(self) -> None:
        self.stop_count += 1
        if self.fail_stop is not None:
            message = self.fail_stop
            self.fail_stop = None
            raise RuntimeError(message)
        self.started = False
        self._acquiring = False

    def destroy(self) -> None:
        self.destroyed = True
        self.started = False
        self._acquiring = False

    def fetch(self, timeout=None) -> FakeBuffer:
        if self.fail_next_fetch is not None:
            message = self.fail_next_fetch
            self.fail_next_fetch = None
            raise TimeoutError(message) if "timeout" in message.lower() \
                else RuntimeError(message)
        if self.destroyed:
            raise RuntimeError("camera destroyed")
        if not self.started:
            raise RuntimeError("camera not started")
        self.fetch_count += 1
        if self.stale_frames:
            # 模拟 FIFO 里还留着旧配置下的帧
            return FakeBuffer(FakePayload(self.stale_frames.pop(0)))
        # 逻辑帧数从节点读 —— configure() 写多少，这里就生成多少。
        if self.override_frame_count is not None:
            logical_frames = int(self.override_frame_count)
        else:
            logical_frames = int(
                self.node_map.AcquisitionBurstFrameCount.value or 4)
        # **rawIQ 布局给 2 * n_frames 个平面**：block 0 是旧驱动的 "I"
        # 栈，block 1 是 "Q" 栈。两个块必须有明显不同的模式，否则"把
        # 两个块混在一起"的 bug 在测试里看不出来。
        #
        # A ramp plus noise, so differences are non-trivial but stable.
        base = np.arange(self._height * self._width,
                         dtype=np.uint16).reshape(self._height, self._width)
        components = []
        for block in range(2):
            offset = 0 if block == 0 else 1000
            for _ in range(max(1, logical_frames)):
                if self.override_component_count is not None:
                    break
                noise = self._rng.integers(
                    0, 8, (self._height, self._width), dtype=np.uint16)
                data = (base + offset + noise).astype(np.uint16)
                if self.flat_components:
                    # 真实 Harvesters 的 component.data 是展平的一维缓冲
                    data = data.reshape(-1)
                components.append(FakeComponent(data))
        if self.override_component_count is not None:
            total = int(self.override_component_count)
            components = []
            for index in range(total):
                noise = self._rng.integers(
                    0, 8, (self._height, self._width), dtype=np.uint16)
                data = (base + (0 if index < total // 2 else 1000)
                        + noise).astype(np.uint16)
                if self.flat_components:
                    data = data.reshape(-1)
                components.append(FakeComponent(data))
        return FakeBuffer(FakePayload(components))

    def drain(self) -> None:
        """Flush the queued frames, like the producer's queue reset."""
        self.drain_count += 1
        if self.fail_drain is not None:
            message = self.fail_drain
            self.fail_drain = None
            raise RuntimeError(message)
        self.stale_frames.clear()


class FakeDeviceInfo:
    def __init__(self, id_: str) -> None:
        self.id_ = id_


class FakeHarvester:
    """Stands in for ``harvesters.core.Harvester``."""

    def __init__(self, device_ids=None, height: int = DEFAULT_HEIGHT,
                 width: int = DEFAULT_WIDTH, seed: int = 1234) -> None:
        # **不能用 device_ids or [...]**：空列表是 falsy，会把
        # "发现的设备是空的" 这条路径变成"有一个默认设备"。
        if device_ids is None:
            device_ids = ["DiaphusTL_DEV_192.168.2.78"]
        self.device_info_list = [FakeDeviceInfo(id_) for id_ in device_ids]
        self._height = height
        self._width = width
        self._seed = seed
        self.added_files: list[str] = []
        self.update_count = 0
        self.created: list[FakeCamera] = []
        #: Raise from ``update()`` to exercise discovery failures.
        self.fail_update: str | None = None

    def add_file(self, path: str) -> None:
        self.added_files.append(path)

    def update(self) -> None:
        self.update_count += 1
        if self.fail_update is not None:
            message = self.fail_update
            self.fail_update = None
            raise RuntimeError(message)

    def create(self, index: int) -> FakeCamera:
        camera = FakeCamera(self._height, self._width, self._seed)
        self.created.append(camera)
        return camera
