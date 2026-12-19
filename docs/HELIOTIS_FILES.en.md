# Heliotis C4 settings and single-burst files

Open Device Interface -> Camera, or `python -m devicegui.camera_app`.
Hardware/Simulated and Intensity/Lock-in are independent choices.

## Save and load acquisition settings

**Save settings…** writes the validated values shown in the form to a reusable
JSON preset. It also works while disconnected. Unapplied draft values are saved
as `config`, not described as hardware readbacks.

**Load settings…** accepts those presets or a burst's JSON metadata
(`applied_config`). It validates the whole configuration before changing the
form. While connected it automatically applies the settings; an acquisition
mode change first releases the old session and reconnects with the new profile.
While disconnected it prepares the draft for Connect. Backend failures appear
in the log/status; loading a file is not treated as successful hardware apply.

Acquisition settings apply to the camera selected in the connection form.
Readbacks, device provenance, timestamps and offset-map descriptions are not
hardware commands. An offset map's pixel arrays are not present in the JSON,
so loading it does not restore an old calibration. Applying settings disables
correction under the existing map-compatibility rules.

The form supports the fixed 4-frame/100-period intensity profile, five-row
lock-in crop, three sensitivity decimal places, two reference-deviation decimal
places and a 0-100% deviation range. Files outside those form capabilities are
rejected rather than silently rounded or changed. Connection, switching,
calibration and close lock the settings actions.

## One burst and its length

**Burst frames** controls the requested number of I frames and Q frames in a
single hardware burst (software range 4-900; default 20). Apply, acquire a new
burst, then Stop and Save burst. The Frame selector chooses one frame to view;
saving exports every retained frame. Firmware-dependent leading discard is
recorded separately. Changing the burst length makes the old offset profile
incompatible. Large bursts require proportionally more memory.

Each Save burst click exports the latest completed burst. This workflow has no
multi-burst recorder or automatic continuous disk recording.

## Save burst: TIFF default, NPZ optional

Choose TIFF for the old analysis workflow. Given a base name `measurement.tif`:

| File | Contents |
| --- | --- |
| `measurement_I.tif`, `measurement_Q.tif` | Paired float32 stacks, axes `(frame, row, column)`; corrected when effective correction is enabled, otherwise raw |
| `measurement_I_raw.tif`, `measurement_Q_raw.tif` | Additional raw stacks when correction is active |
| `measurement_offset_I_map.tif`, `measurement_offset_Q_map.tif` | Float64 offset maps when correction is active |
| `measurement_metadata.json` | Settings, readbacks, file roles/dtypes, geometry, frame counts, processing state, map identity and timestamp provenance |

All companion files use the same base name. Choose a new base name if companions
already exist. TIFF data are staged before publication; metadata is published
last. Publication uses exclusive creation, so a same-named file created after
the initial check is preserved and the export fails instead of overwriting it.
Frames are written one at a time without allocating a second full corrected
stack. Export preserves the packet geometry; display ROI, colours, contrast and
the selected displayed channel do not crop or recolour the data.

Float32 stacks match the supplied old writer and preserve negative values;
float64-to-float32 rounding is documented by the stored dtype. The maps retain
float64 precision. No extra temporal-mean subtraction, normalization or uint16
conversion is performed. The JSON provides the old writer's `camera`/`led`
metadata aliases. The separate analysis GUI's reader still needs a real file
compatibility check, including its geometry and metadata expectations.

The optional **NumPy burst (.npz)** format retains the existing float64 arrays
and embedded metadata plus a `.json` sidecar. **Save image…** produces a PNG of
the current displayed frame and colour scale.

TIFF export requires `tifffile` in the camera's Python environment (listed in
`requirements-heliotis.txt`). It is imported only for TIFF export; other tools,
simulation and NPZ do not require the TIFF package. The lab already reported
`tifffile 2026.8.23`; keep the working camera environment unless a specific
problem requires a change.

## Validation status

User hardware feedback covers basic intensity/lock-in switching, I -> Amplitude,
colour maps, Stop, popout and offset controls. An uploaded 20-frame corrected
burst passed exact `raw - offset` arithmetic checks for both I/Q channels; its
offset map recorded 10/10 successful captures. This does not establish optical
phase/gain calibration or independently reproduce the map from its ten captures.

The new JSON actions and TIFF workflow require lab acceptance. Test importing a
saved JSON, changing burst length, exporting paired TIFF/JSON, opening them in
the existing analyzer, cancellation/reconnection and sustained operation.
