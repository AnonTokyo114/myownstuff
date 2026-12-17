"""Heliotis C4 stage-0 environment check.

Run this **on the lab computer, before changing anything**. It records the
interpreter, the vendor packages, the GenTL producer path, the discovered
camera identities and, optionally, one minimal acquisition. Nothing is written
into the repository and nothing is modified.

    python tools/heliotis_check.py
    python tools/heliotis_check.py --json heliotis-baseline.json
    python tools/heliotis_check.py --acquire --json heliotis-baseline.json
    python tools/heliotis_check.py --lockin --lockin-cycles 3
    python tools/heliotis_check.py --dump-nodes nodes.txt

Every check is independent: a missing SDK or producer still produces a report
describing what is present, so this is useful on both the lab machine and a
development machine.

The reason this exists: the handoff report warns that "Python 3.14 working for
PM100D does not establish GenICam wheel or vendor producer compatibility". The
interpreter and the producer are the two things that decide whether the camera
window can run in-process or has to be a separate process, and that decision is
expensive to reverse.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import traceback
from pathlib import Path

#: The environment variable the driver reads its producer path from.
CTI_ENV_VAR = "DIAPHUS_GENTL64_FILE"

#: Packages worth recording. Missing ones are reported, not fatal.
PACKAGES = ("harvesters", "genicam", "numpy", "packaging",
            "pyqtgraph", "tifffile", "PySide6")

#: Vendor identity strings, so a machine with a different CTI is noticed.
EXPECTED_DEVICE_NAME = "DiaphusTL_DEV_192.168.2.78"

#: Enumeration timeout. The successful lab diagnostic used 5000 ms.
ENUMERATION_TIMEOUT_MS = 5000

#: ``python tools/heliotis_check.py`` puts ``tools/`` on ``sys.path[0]`` and
#: ``core`` is not there, so importing the backend at module level failed with
#: "No module named 'core'" — even ``--help`` could not start. Add the repository
#: root first, before any project import.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: Share the backend's implementation of "update with an explicit timeout".
from core.heliotis.session import (  # noqa: E402
    update_with_timeout,
)


def _reset_harvester(harvester) -> None:
    """Release the producer. Failures are reported, never swallowed."""
    if harvester is None:
        return
    reset = getattr(harvester, "reset", None)
    if not callable(reset):
        return
    try:
        reset()
    except Exception as exc:                         # noqa: BLE001
        _warn("reset", f"producer reset failed: {type(exc).__name__}: {exc}")


def _section(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 60 - len(title)))


def _ok(label: str, value) -> None:
    print(f"  [ok]   {label}: {value}")


def _warn(label: str, value) -> None:
    print(f"  [warn] {label}: {value}")


def _miss(label: str, value) -> None:
    print(f"  [--]   {label}: {value}")


# ----------------------------------------------------------------------
def python_environment() -> dict:
    _section("Interpreter")
    info = {
        "executable": sys.executable,
        "version": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "architecture": platform.machine(),
        "platform": platform.platform(),
        "bitness": 64 if sys.maxsize > 2**32 else 32,
        "frozen": bool(getattr(sys, "frozen", False)),
    }
    for key, value in info.items():
        _ok(key, value)

    # A 32-bit interpreter cannot load a 64-bit producer, and vice versa. This
    # is a common and confusing failure, so state it explicitly.
    if info["bitness"] != 64:
        _warn("bitness", "not 64-bit — most vendor producers are 64-bit only")
    return info


def installed_packages() -> dict:
    _section("Packages")
    recorded = {}
    for name in PACKAGES:
        try:
            module = __import__(name)
        except Exception as exc:                     # noqa: BLE001
            _miss(name, f"{type(exc).__name__}: {exc}")
            recorded[name] = None
            continue
        version = getattr(module, "__version__", None)
        location = getattr(module, "__file__", None)
        recorded[name] = {"version": version, "location": location}
        if name in ("harvesters", "genicam"):
            _ok(name, version)
        else:
            _ok(name, version)
    if recorded.get("harvesters") is None:
        _warn("summary", "Harvesters missing — the camera backend cannot "
                         "connect on this machine")
    return recorded


def pip_freeze() -> list[str]:
    """The full environment, for diffing between machines."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "freeze"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception:                                # noqa: BLE001
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def producer_path() -> dict:
    _section("GenTL producer")
    raw = os.environ.get(CTI_ENV_VAR)
    info = {"variable": CTI_ENV_VAR, "raw": raw, "exists": False,
            "resolved": None, "size": None, "loadable": None}
    if not raw:
        _miss(CTI_ENV_VAR, "not set — the driver raises EnvironmentError")
        return info
    _ok(CTI_ENV_VAR, raw)
    path = Path(raw)
    if not path.exists():
        _miss("exists", f"no such file: {raw}")
        return info
    info["exists"] = True
    info["resolved"] = str(path.resolve())
    info["size"] = path.stat().st_size
    _ok("resolved", info["resolved"])
    _ok("size", f"{info['size']:,} bytes")

    # Actually try to load it. On Windows a missing DLL dependency surfaces
    # here rather than at connect time.
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.WinDLL(str(path))
            info["loadable"] = True
            _ok("loadable", "ctypes loaded the producer")
        except Exception as exc:                     # noqa: BLE001
            info["loadable"] = False
            _miss("loadable", f"{type(exc).__name__}: {exc}")
            _warn("hint", "a missing native dependency or a wrong "
                          "architecture produces this")
    else:
        _ok("loadable", "skipped (not Windows)")
    return info


def discovery(ip_address: str) -> dict:
    """Open the producer and list devices. Does not create a camera."""
    _section("Discovery")
    info = {"available": False, "devices": [], "error": None}
    try:
        from harvesters.core import Harvester        # noqa: PLC0415
    except Exception as exc:                         # noqa: BLE001
        _miss("harvesters", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info

    cti = os.environ.get(CTI_ENV_VAR)
    if not cti:
        _miss("producer", f"{CTI_ENV_VAR} is not set")
        info["error"] = "producer path not set"
        return info

    harvester = None
    devices = []
    try:
        harvester = Harvester()
        harvester.add_file(cti)
        update_with_timeout(harvester)
        info["available"] = True
        # **在 reset 之前**把设备信息复制成普通 dict。真实 SDK 的 reset()
        # 会清空 device_info_list；先 reset 再读会得到空列表，于是"发现
        # 了相机"被报告成"没有设备"。
        for index, entry in enumerate(harvester.device_info_list):
            record = {
                "index": index,
                "id": getattr(entry, "id_", ""),
                "vendor": getattr(entry, "vendor", None),
                "model": getattr(entry, "model", None),
                "serial": getattr(entry, "serial_number", None),
                "version": getattr(entry, "version", None),
                "tl_type": getattr(entry, "tl_type", None),
            }
            devices.append(record)
            _ok(f"device {index}", record["id"])
    except Exception as exc:                         # noqa: BLE001
        _miss("update", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        info["devices"] = devices
        return info
    finally:
        _reset_harvester(harvester)

    if not devices:
        _warn("devices", "the producer reported none")
    info["devices"] = devices

    def _matches(identity: str) -> bool:
        identity = identity or ""
        if identity == ip_address:
            return True
        import re as _re
        if _re.fullmatch(r"(?<!\d)\d{1,3}(?:\.\d{1,3}){3}(?!\d)", ip_address):
            return ip_address in _re.findall(
                r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)", identity)
        return False

    match = [d["index"] for d in devices
             if _matches(d["id"] or "")]
    if match:
        _ok("matching", f"device {match[0]} matches {ip_address}")
    elif devices:
        _warn("matching", f"no device matches {ip_address}; the driver would "
                          f"refuse to connect")
    info["matching_index"] = match[0] if match else None
    return info


def node_dump(ip_address: str, destination: Path) -> dict:
    """Write the node map to a text file.

    Useful for confirming the firmware exposes the registers the strategies
    write. Creating a camera is required, so this is opt-in.
    """
    _section("Node map")
    info = {"written": None, "count": 0, "error": None}
    harvester = None
    try:
        from harvesters.core import Harvester        # noqa: PLC0415
        harvester = Harvester()
        harvester.add_file(os.environ[CTI_ENV_VAR])
        update_with_timeout(harvester)
        # **不**因为找不到就退回设备 0：那会在用户以为连的是另一台
        # 相机时打开实际插着的那台。与后端的规则保持一致。
        index = None
        identities = []
        for candidate, entry in enumerate(harvester.device_info_list):
            identity = getattr(entry, "id_", "") or ""
            identities.append(identity)
            import re as _re
            if identity == ip_address or (
                    _re.fullmatch(r"(?<!\d)\d{1,3}(?:\.\d{1,3}){3}(?!\d)", ip_address)
                    and ip_address in _re.findall(
                        r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)", identity)):
                index = candidate
                break
        if index is None:
            raise RuntimeError(
                f"No device matching {ip_address}. Discovered: {identities}. "
                f"Refusing to open device 0 under a different name.")
        camera = harvester.create(index)
    except Exception as exc:                         # noqa: BLE001
        _miss("create", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        _reset_harvester(locals().get("harvester"))
        return info

    try:
        node_map = camera.remote_device.node_map
        names = []
        for name in dir(node_map):
            if name.startswith("_"):
                continue
            try:
                value = getattr(node_map, name).value
            except Exception:                        # noqa: BLE001
                continue
            names.append(f"{name} = {value!r}")
        destination.write_text("\n".join(names) + "\n", encoding="utf-8")
        info["written"] = str(destination)
        info["count"] = len(names)
        _ok("written", f"{len(names)} readable nodes -> {destination}")
    finally:
        try:
            camera.destroy()
        except Exception as exc:                     # noqa: BLE001
            _warn("destroy", f"{type(exc).__name__}: {exc}")
        _reset_harvester(harvester)
    return info


def minimal_acquisition(ip_address: str) -> dict:
    """One burst through the real backend, to prove the numbers line up."""
    _section("Minimal acquisition")
    info = {"ok": False, "error": None, "packet": None}
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    try:
        from core.heliotis import CameraSession, IntensityConfig
    except Exception as exc:                         # noqa: BLE001
        _miss("backend", f"{type(exc).__name__}: {exc}")
        info["error"] = str(exc)
        return info

    config = IntensityConfig(ip_address=ip_address)
    session = CameraSession(connect_retries=1)
    try:
        session.connect(config)
        _ok("connect", session.status()["state"])
        packet = session.acquire_once()
        _ok("packet", packet.summary())
        info["packet"] = {
            "mode": packet.mode,
            "shape": list(packet.shape),
            "burst_id": packet.burst_id,
            "session_revision": packet.session_revision,
            "dtype": str(packet.image.dtype),
            "min": float(packet.image.min()),
            "max": float(packet.image.max()),
            "host_time_s": packet.host_time_s,
            "notes": list(packet.notes),
        }
        info["ok"] = True

        nodes = session._camera.remote_device.node_map
        for name in ("DeviceTemperature", "SensorPixelWidth",
                     "AcquisitionBurstFrameCount"):
            try:
                _ok(name, getattr(nodes, name).value)
            except Exception:                        # noqa: BLE001
                _miss(name, "not readable")
    except Exception as exc:                         # noqa: BLE001
        _miss("acquisition", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        previous_error = session.last_error
        try:
            session.close()
        except Exception as exc:                     # noqa: BLE001
            info["ok"] = False
            info["error"] = info["error"] or f"close failed: {exc}"
            _miss("close", f"{type(exc).__name__}: {exc}")
        else:
            close_error = session.last_error
            if close_error and close_error != previous_error:
                info["ok"] = False
                info["error"] = (info["error"]
                                 or f"close failed: {close_error}")
                _miss("close", close_error)
    return info


def minimal_lockin_acquisition(ip_address: str, cycles: int = 1) -> dict:
    """One or more lock-in bursts through the real backend.

    Reports the applied settings, raw/logical plane counts, I/Q shapes and
    ranges, and supports repeated connect/acquire/close cycles. This is the
    first-hardware-check path for the separate lock-in profile; its payload
    layout is a legacy assumption until this succeeds.
    """
    _section("Minimal lock-in acquisition")
    info = {
        "ok": False,
        "error": None,
        "cycles_requested": max(1, int(cycles)),
        "cycles_completed": 0,
        "config": None,
        "readback": None,
        "packet": None,
        "nodes": {},
        "cleanup_error": None,
    }
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    try:
        from dataclasses import asdict
        from core.heliotis import CameraError, CameraSession, LockInConfig
    except Exception as exc:                         # noqa: BLE001
        _miss("backend", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info

    config = LockInConfig(ip_address=ip_address)
    info["config"] = asdict(config)
    _ok("config", config.describe())
    session = CameraSession(connect_retries=1)
    try:
        for cycle in range(info["cycles_requested"]):
            session.connect(config)
            _ok(f"connect cycle {cycle + 1}", session.status()["state"])
            packet = session.acquire_once()
            _ok(f"packet cycle {cycle + 1}", packet.summary())
            if cycle == 0:
                info["readback"] = dict(packet.readback)
                info["packet"] = {
                    "mode": packet.mode,
                    "shape": list(packet.shape),
                    "iq_shape": list(packet.iq.shape),
                    "dtype": str(packet.iq.dtype),
                    "raw_planes": packet.raw_planes,
                    "logical_frames": packet.shape[0],
                    "leading_frames_discarded": (
                        packet.leading_frames_discarded),
                    "burst_id": packet.burst_id,
                    "session_revision": packet.session_revision,
                    "host_time_s": packet.host_time_s,
                    "i_min": float(packet.i_stack.min()),
                    "i_max": float(packet.i_stack.max()),
                    "q_min": float(packet.q_stack.min()),
                    "q_max": float(packet.q_stack.max()),
                    "readback": dict(packet.readback),
                    "notes": list(packet.notes),
                }
                _ok("I/Q shape", list(packet.iq.shape))
                _ok("raw planes", packet.raw_planes)
                _ok("logical frames", packet.shape[0])
                _ok("leading frames discarded",
                    packet.leading_frames_discarded)
                _ok("I range", f"{float(packet.i_stack.min()):.6g} .. "
                    f"{float(packet.i_stack.max()):.6g}")
                _ok("Q range", f"{float(packet.q_stack.min()):.6g} .. "
                    f"{float(packet.q_stack.max()):.6g}")
                nodes = session._camera.remote_device.node_map
                for name in (
                    "Height", "Width", "AcquisitionBurstFrameCount",
                    "DeviceOperationMode", "Scan3dExtractionMethod",
                    "LockInTargetReferenceFrequency",
                    "LockInActualReferenceFrequency",
                    "LockInTargetTimeConstantNPeriods",
                    "LockInSensitivity", "LockInCoupling",
                    "LockInReferenceSourceType",
                    "LockInReferenceSourceSignal",
                    "LockInReferenceFrequencyScaler",
                    "LockInExpectedFrequencyDeviation",
                    "TriggerSelector", "TriggerMode", "TriggerSource",
                    "FrameRate", "DeviceFirmwareVersion",
                ):
                    try:
                        value = getattr(nodes, name).value
                        info["nodes"][name] = value
                        _ok(name, value)
                    except Exception:                # noqa: BLE001
                        _miss(name, "not readable")
            session.close()
            # session.close() records stop/destroy/producer-reset failures
            # in last_error instead of raising; do not report a failed handle
            # release as a successful cycle.
            close_error = session.last_error
            if close_error:
                info["cleanup_error"] = close_error
                raise CameraError(f"Session cleanup failed: {close_error}")
            info["cycles_completed"] = cycle + 1
            _ok(f"close cycle {cycle + 1}", session.status()["state"])
        info["ok"] = True
    except Exception as exc:                         # noqa: BLE001
        _miss("lock-in acquisition", f"{type(exc).__name__}: {exc}")
        info["error"] = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        try:
            session.close()
        except Exception:                            # noqa: BLE001
            pass
    return info


def warnings_summary(report: dict) -> list[str]:
    """The things that would stop the camera window from working."""
    problems = []
    if report["python"]["bitness"] != 64:
        problems.append("interpreter is not 64-bit")
    if report["packages"].get("harvesters") is None:
        problems.append("harvesters is not installed")
    if not report["producer"]["exists"]:
        problems.append(f"{CTI_ENV_VAR} is unset or missing")
    elif report["producer"].get("loadable") is False:
        problems.append("the GenTL producer failed to load")
    discovery_info = report["discovery"]
    if discovery_info["error"]:
        problems.append(f"discovery failed: {discovery_info['error']}")
    elif not discovery_info["devices"]:
        problems.append("the producer reported no devices")
    elif discovery_info.get("matching_index") is None:
        problems.append("no discovered device matches the configured address")
    if report.get("acquisition") and not report["acquisition"]["ok"]:
        problems.append("the minimal acquisition failed")
    if report.get("lockin") and not report["lockin"]["ok"]:
        problems.append("the minimal lock-in acquisition failed")
    # --dump-nodes 也是被请求的操作：它失败同样要反映在退出码里，
    # 否则一次失败的导出会让总结说"没有阻塞项"。
    if report.get("nodes") and report["nodes"].get("written") is None:
        detail = report["nodes"].get("error") or "unknown error"
        problems.append(f"the requested node dump failed: {detail}")
    return problems


# ----------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Record the Heliotis C4 working environment.")
    parser.add_argument("--ip", default=EXPECTED_DEVICE_NAME,
                        help="camera identity or IP to look for "
                             f"(default: {EXPECTED_DEVICE_NAME})")
    parser.add_argument("--json", default=None,
                        help="write the full report as JSON")
    parser.add_argument("--dump-nodes", default=None, metavar="FILE",
                        help="write the camera node map to FILE (opens the "
                             "camera)")
    parser.add_argument("--acquire", action="store_true",
                        help="run one minimal burst through core.heliotis")
    parser.add_argument("--lockin", action="store_true",
                        help="run minimal lock-in bursts through the separate "
                             "lock-in profile (stage 3 hardware check)")
    parser.add_argument("--lockin-cycles", type=int, default=1, metavar="N",
                        help="connect/acquire/close cycles for --lockin "
                             "(default: 1)")
    parser.add_argument("--freeze", action="store_true",
                        help="include `pip freeze` output (can be long)")
    args = parser.parse_args(argv)

    print("Heliotis C4 stage-0 check")
    print("Nothing is modified; run this before changing any package.")

    report = {
        "generated_at": __import__("datetime").datetime.now().isoformat(
            timespec="seconds"),
        "command": " ".join(sys.argv),
        "python": python_environment(),
        "packages": installed_packages(),
        "producer": producer_path(),
        "discovery": discovery(args.ip),
    }

    if args.dump_nodes:
        report["nodes"] = node_dump(args.ip, Path(args.dump_nodes))

    if args.acquire:
        report["acquisition"] = minimal_acquisition(args.ip)

    if args.lockin:
        report["lockin"] = minimal_lockin_acquisition(args.ip,
                                                       args.lockin_cycles)

    if args.freeze:
        report["pip_freeze"] = pip_freeze()

    problems = warnings_summary(report)
    _section("Summary")
    if problems:
        for problem in problems:
            print(f"  [{len(problems)}] {problem}")
        print("\n  The camera window cannot run on this machine until these "
              "are resolved.")
    else:
        print("  No blocking problems found. Record this report and keep it "
              "with the working configuration.")

    if args.json:
        Path(args.json).write_text(
            json.dumps(report, indent=2, default=str) + "\n",
            encoding="utf-8")
        print(f"\n  Report written to {args.json}")

    print("\n  Next: keep this report next to the working camera profile, and "
          "compare it after any upgrade.")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
