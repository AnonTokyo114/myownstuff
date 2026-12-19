"""Camera settings documents and paired, numeric I/Q TIFF exports.

No Qt or vendor SDK imports. tifffile is loaded only when exporting TIFF.
"""
from __future__ import annotations

from dataclasses import asdict, fields
import errno
import json
import os
from pathlib import Path
import shutil
import tempfile

import numpy as np

from core.heliotis.models import (
    CROP_PIXELS, N_FRAMES, N_PERIODS, CameraError, IntensityConfig,
    LockInConfig, LockInOffsetMap, LockInPacket,
)
from core.heliotis.lockin import offset_map_packet_differences
from core.heliotis.timing import validate_timing

SETTINGS_FORMAT = "heliotis-camera-settings/1"


def _publish_exclusive(source: Path, destination: Path) -> None:
    """Publish *source* at *destination* without overwriting an existing file."""
    try:
        os.link(source, destination)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        # Hard links are not available on every filesystem/share. Fall back
        # to an exclusive-create copy, which still refuses to overwrite.
        if exc.errno not in (
                errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EOPNOTSUPP,
                errno.EXDEV, errno.EINVAL, errno.ENOSYS):
            raise
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(destination, flags, 0o666)
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            raise FileExistsError(
                errno.EEXIST, os.strerror(errno.EEXIST), str(destination)
            ) from exc
        raise
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as staged:
            shutil.copyfileobj(staged, target)
    except BaseException:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def settings_document(config: IntensityConfig | LockInConfig) -> dict:
    if isinstance(config, IntensityConfig):
        validate_timing(config.ref_frequency_hz, config.exposure_us, config.n_periods)
    values = asdict(config)
    # Acquisition presets apply to the target selected in the connection form.
    values.pop("ip_address", None)
    return {"format": SETTINGS_FORMAT,
            "mode": "lockin" if isinstance(config, LockInConfig) else "intensity",
            "config": values}


def read_settings(path, *, camera_address: str):
    """Read a preset or an exported burst's applied_config, atomically.

    Only settings representable by the current camera form are accepted.
    Readbacks/offset metadata are provenance, never hardware commands.
    """
    path = Path(path)
    if path.stat().st_size > 2 * 1024**2:
        raise CameraError("Settings JSON must be smaller than 2 MiB.")
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise CameraError(f"Invalid settings JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise CameraError("Settings JSON must contain an object.")
    if document.get("format") not in (
            None, SETTINGS_FORMAT, "heliotis-lockin-burst/1",
            "heliotis-lockin-tiff/1"):
        raise CameraError("Unsupported camera settings format/version.")
    mode = document.get("mode")
    if mode not in ("intensity", "lockin"):
        raise CameraError("Settings mode must be 'intensity' or 'lockin'.")
    values = document.get("applied_config", document.get("config"))
    if not isinstance(values, dict):
        raise CameraError("Settings require a config or applied_config object.")
    values = dict(values)
    embedded_mode = values.pop("mode", mode)
    if embedded_mode != mode:
        raise CameraError("Configuration mode disagrees with document mode.")
    cls = LockInConfig if mode == "lockin" else IntensityConfig
    # These are derived values in an intensity status snapshot.
    if mode == "intensity":
        values.pop("frame_duration_us", None)
        values.pop("max_exposure_us", None)
    unknown = set(values) - {field.name for field in fields(cls)}
    if unknown:
        raise CameraError(f"Unknown acquisition settings: {', '.join(sorted(unknown))}.")
    values["ip_address"] = camera_address
    config = cls(**values)
    if isinstance(config, LockInConfig):
        for name in ("reference_source_signal", "measurement_trigger_source"):
            value = getattr(config, name)
            if value is not None and (not isinstance(value, str)
                                      or not value.strip()):
                raise CameraError(f"{name} must be a non-empty string or null.")
            if value is not None and value != value.strip():
                raise CameraError(
                    f"{name} must not have leading or trailing whitespace.")
        if config.crop_pixels != CROP_PIXELS:
            raise CameraError(f"This camera window supports crop_pixels={CROP_PIXELS}.")
        for name, precision in (("sensitivity", 3), ("expected_frequency_deviation", 2)):
            if getattr(config, name) != round(getattr(config, name), precision):
                raise CameraError(f"{name} supports up to {precision} decimal places in this window.")
    else:
        if config.n_frames != N_FRAMES or config.n_periods != N_PERIODS:
            raise CameraError(f"Intensity uses the fixed {N_FRAMES}-frame/{N_PERIODS}-period profile.")
        validate_timing(config.ref_frequency_hz, config.exposure_us, config.n_periods)
    return config


def write_tiff_burst(path, packet: LockInPacket, metadata: dict,
                     offset_map: LockInOffsetMap | None = None) -> Path:
    """Write paired float32 stacks and JSON, staging the complete file set.

    Main I/Q files hold corrected frames when enabled, otherwise raw frames.
    Corrected exports additionally retain raw stacks and float64 offset maps.
    Conversion/subtraction is per frame; no full corrected burst is allocated.
    A unique basename is required, protecting existing companion files.
    """
    try:
        import tifffile
    except ImportError as exc:
        raise CameraError("TIFF export needs tifffile in this Python environment.") from exc
    if not isinstance(packet, LockInPacket):
        raise CameraError("TIFF burst export requires a lock-in packet.")
    active = bool(metadata.get("correction", {}).get("effective"))
    if active != (offset_map is not None):
        raise CameraError("Correction status and the supplied offset map disagree.")
    if offset_map is not None:
        differences = offset_map_packet_differences(
            offset_map, packet, camera_identity=metadata.get("camera_identity"))
        if differences:
            raise CameraError("Offset map is incompatible with this burst: "
                              + ", ".join(sorted(differences)))
    path = Path(path)
    base = path.with_suffix("") if path.suffix.lower() in (".tif", ".tiff") else path
    files = {}
    for channel in ("i", "q"):
        suffix = channel.upper()
        if active:
            files[f"{channel}_corrected"] = f"{base.name}_{suffix}.tif"
            files[f"{channel}_raw"] = f"{base.name}_{suffix}_raw.tif"
            # Keep map filenames distinct from the *_I.tif / *_Q.tif
            # measurement-pair pattern used by legacy analysis tools.
            files[f"offset_{channel}"] = f"{base.name}_offset_{suffix}_map.tif"
        else:
            files[f"{channel}_raw"] = f"{base.name}_{suffix}.tif"
    metadata_path = base.parent / f"{base.name}_metadata.json"
    destinations = [base.parent / name for name in files.values()] + [metadata_path]
    for dest in destinations:
        if dest.exists():
            raise CameraError(f"{dest.name} already exists; choose a new TIFF base name.")
    # JSON round trip also gives an independent, JSON-friendly metadata snapshot.
    result = json.loads(json.dumps(metadata, default=str))
    result.update(format="heliotis-lockin-tiff/1", files=files,
                  storage_dtype="float32", stack_axes="TYX",
                  offset_map_storage_dtype="float64" if active else None,
                  n_frames=packet.n_frames,
                  temporal_offset_removed_on_save=False,
                  offset_correction_enabled=active,
                  raw_copy_also_saved=active)
    config, readback = asdict(packet.config), dict(packet.readback)
    # Preserve the old writer's camera/led metadata aliases for its readers.
    result["camera"] = {**config, "ref_freq": config["ref_frequency_hz"],
                        "time_constant": config["time_constant_periods"],
                        "actual_reference_frequency": readback.get("actual_ref_frequency_hz"),
                        "frame_rate": readback.get("frame_rate_fps")}
    result["led"] = readback.get("led_settings", {})
    rate = readback.get("frame_rate_fps")
    result["frame_duration_s"] = (1.0 / rate if isinstance(rate, (int, float))
                                   and np.isfinite(rate) and rate > 0 else None)
    published = []
    with tempfile.TemporaryDirectory(prefix=".heliotis-tiff-", dir=base.parent) as tmp:
        staging = Path(tmp)
        for key, filename in files.items():
            if key.startswith("offset_"):
                array = offset_map.offset_i if key == "offset_i" else offset_map.offset_q
                tifffile.imwrite(staging / filename, array, photometric="minisblack", metadata=None)
                continue
            channel = 0 if key.startswith("i_") else 1
            offset = None
            if key.endswith("_corrected"):
                offset = offset_map.offset_i if channel == 0 else offset_map.offset_q
            big = packet.n_frames * packet.shape[1] * packet.shape[2] * 4 > 2**32 - 2**25
            with tifffile.TiffWriter(staging / filename, bigtiff=big) as writer:
                for frame in packet.iq[channel]:
                    values = frame if offset is None else frame - offset
                    with np.errstate(over="raise", invalid="raise"):
                        stored = values.astype(np.float32)
                    writer.write(stored, photometric="minisblack", contiguous=True, metadata=None)
        (staging / metadata_path.name).write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf-8")
        try:
            # Publish metadata last: it describes a completed set of files.
            for dest in destinations:
                try:
                    _publish_exclusive(staging / dest.name, dest)
                except FileExistsError as exc:
                    raise CameraError(
                        f"{dest.name} already exists; choose a new TIFF base "
                        f"name.") from exc
                published.append(dest)
        except BaseException:
            # Remove only files this export actually published; a competitor
            # created after preflight is preserved byte-for-byte.
            for dest in published:
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    return metadata_path
