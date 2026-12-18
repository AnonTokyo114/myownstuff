# Third-party, lab-derived and licensing notices

This file records identifiable sources and the current licensing status. **It is
not itself a license and does not determine legal ownership.**

## Project license status

- The repository does **not** currently include a `LICENSE` file.
- The actual copyright holder, author details and final license choice have
  **not** been established. MIT was suggested for broad reuse, but it has not
  been adopted by the maintainer.
- Until the rights holder and any lab/institutional/upstream permissions are
  confirmed, the project grants no additional license beyond whatever may
  already apply. A public repository alone is not an MIT license.
- Do not infer the copyright owner from the GitHub account name or from the
  use of AI tools. AI coding tools are not automatically copyright holders.
- If MIT is adopted later, use the standard MIT text with the accurately
  verified copyright name/year, matching statements in `README.md` and
  `README.en.md`, and keep the standard terms (no added noncommercial or
  paper-citation restriction described as MIT).
- `CITATION.cff` has **not** been created because verified author names,
  affiliations, identifiers and publication details were not supplied.
  Citation metadata does not impose a paper-citation requirement and does not
  replace the license.

## AI-assisted development

This project was developed with substantial assistance from AI coding tools.
The maintainer directed the requirements, architectural choices, integration,
and experimental validation. That acknowledgement describes the development
process; it does not override third-party terms, settle copyright ownership, or
turn AI output into an owned grant.

## Identifiable lab-derived sources

The Heliotis C4 support in this repository was ported/integrated from code and
notes supplied by the project maintainer from the laboratory application:

- `Heliotis C4 low-level intensity device class.txt` (intensity node sequence
  and acquisition reference),
- `Heliotis C4 lockin device class.txt` (lock-in configuration, acquisition,
  offset estimation, stale-map checks and LED readbacks),
- `Heliotis C4 camera widget class for two modes including 2 helper class.txt`
  and `Heliotis C4 helper classes.txt` (legacy GUI/display and offset handler
  reference).

The original files are not bundled in this repository. Their applicable
license, permission and institutional ownership terms have **not** been
verified here. Reorganising or rewriting that code with AI assistance does not
by itself remove those obligations. Confirm the source/permission status with
the maintainer/institution before relying on or redistributing that derived
code.

## Third-party libraries and runtimes

These components keep their own upstream licenses; the project's own license
(if any) does not relicense them. They are not bundled by this repository
unless explicitly stated elsewhere.

- **Qt / PySide6** — Qt and PySide6 have their own license terms (including
  LGPL/GPL/commercial options); verify the terms for the actual distribution.
- **Harvesters** and **GenICam** — camera SDK/bindings, installed separately
  on camera machines; see their upstream licenses.
- **GenTL producer (`diaphus.cti`)** — a separately installed vendor component
  (Heliotis/Diaphus), referenced through `DIAPHUS_GENTL64_FILE`; not
  redistributed here.
- **NumPy**, **SciPy**, **Matplotlib**, **tifffile**, **packaging** and other
  Python dependencies — each under its own upstream license; check the
  installed package metadata for the version in use.

## Citations

Standard academic and laboratory citation practices may apply to third-party
software and published work. This repository does not currently contain a
`CITATION.cff` or claim that every user must cite a particular paper.
