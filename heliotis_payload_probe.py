"""Capture C4 raw payload and metadata without assuming one component per frame.

Run from the myownstuff project directory with the camera GUI closed:
    py heliotis_payload_probe.py

Uses the current backend's default intensity configuration. It writes one JSON
report and one NPZ of raw SDK arrays, and releases the buffer, camera, and producer.
It does not construct an intensity image or change the repository's decoder.
"""
from pathlib import Path
import json
import logging
import sys

ROOT = Path.cwd()
if not (ROOT / "core" / "heliotis" / "session.py").is_file():
    raise SystemExit("Run this script from the myownstuff project directory.")
sys.path.insert(0, str(ROOT))

import numpy as np
from harvesters.core import Harvester
from core.heliotis import CameraSession, IntensityConfig

logging.basicConfig(filename="heliotis-payload-debug.log", encoding="utf-8",
                    level=logging.DEBUG, force=True)


def read_attribute(obj, name):
    try:
        return getattr(obj, name)
    except Exception as exc:
        return f"unavailable ({type(exc).__name__})"


def read_node(node_map, name):
    try:
        return getattr(node_map, name).value
    except Exception as exc:
        return f"unavailable ({type(exc).__name__})"


def main():
    report = {"ok": False, "python": sys.executable, "components": []}
    arrays = {}
    try:
        # One producer only, with explicit teardown after the camera closes.
        with Harvester(logger=logging.getLogger("heliotis")) as producer:
            producer.timeout_for_update = 5000
            with CameraSession(harvester_factory=lambda: producer,
                               connect_retries=1) as session:
                session.connect(IntensityConfig(ip_address="192.168.2.78"))
                camera = session._camera  # Diagnostic inspection; not a page API.
                nodes = camera.remote_device.node_map
                report["requested_frames"] = session.config.n_frames
                report["nodes"] = {
                    name: read_node(nodes, name) for name in (
                        "AcquisitionBurstFrameCount", "Height", "Width",
                        "DeviceOperationMode", "Scan3dExtractionMethod",
                        "LowLevelMode", "LockInTargetTimeConstantNPeriods",
                        "LockInTargetReferenceFrequency",
                    )
                }
                camera.start()
                with camera.fetch(timeout=5.0) as buffer:
                    report["component_count"] = len(buffer.payload.components)
                    for index, component in enumerate(buffer.payload.components):
                        # Copy while the SDK buffer is held, before it is requeued.
                        raw = np.array(component.data, copy=True)
                        key = f"component_{index:02d}"
                        arrays[key] = raw
                        info = {
                            "index": index, "array_key": key,
                            "raw_shape": list(raw.shape), "dtype": str(raw.dtype),
                            "elements": int(raw.size),
                            "minimum": float(raw.min()) if raw.size else None,
                            "maximum": float(raw.max()) if raw.size else None,
                        }
                        for name in ("height", "width", "data_format",
                                     "num_components_per_pixel", "source_id"):
                            info[name] = read_attribute(component, name)
                        report["components"].append(info)
                        print(f"Component {index}: shape={raw.shape}, dtype={raw.dtype}, "
                              f"format={info['data_format']}, source={info['source_id']}")
                report["ok"] = True
        np.savez_compressed(ROOT / "heliotis-payload.npz", **arrays)
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        logging.exception("Raw payload probe failed")
        raise
    finally:
        (ROOT / "heliotis-payload.json").write_text(
            json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")

    print("Requested frames:", report["requested_frames"])
    print("Camera burst register:", report["nodes"]["AcquisitionBurstFrameCount"])
    print("Payload components:", report["component_count"])
    print("Saved heliotis-payload.json and heliotis-payload.npz")
    return report


if __name__ == "__main__":
    main()
