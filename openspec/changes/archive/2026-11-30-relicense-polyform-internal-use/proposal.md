# Proposal

## Why

Qi's source was placed under the source-available **PolyForm Internal Use 1.0.0**
license, replacing the permissive MIT license. The `LICENSE` file, `pyproject.toml`
metadata, and the `README.md` license section are already updated; a handful of
prose references still describe Qi as MIT-licensed and must be brought in line so
the license is stated consistently everywhere it appears.

## What Changes

- **BREAKING** License changes from MIT (OSI-approved, permissive, redistributable) to
  PolyForm Internal Use 1.0.0 (source-available, internal use only, **no
  redistribution**).
- `LICENSE` already contains the PolyForm Internal Use 1.0.0 text plus the Required
  Notice header (copyright + commercial-licensing contact).
- `pyproject.toml` already declares `license = "LicenseRef-PolyForm-Internal-Use-1.0.0"`
  and `license-files = ["LICENSE"]` (PolyForm is not an SPDX standard id, so the
  `LicenseRef-` custom-expression form is used).
- `README.md` "License" section already names PolyForm Internal Use.
- `SECURITY.md` still calls Qi a "public, MIT-licensed SDK" — update to PolyForm.
- `AGENTS.md` still calls Qi "public, MIT" — update to PolyForm.
- No other active file references MIT; archived OpenSpec changes that describe the
  historical MIT state remain untouched.

## Capabilities

### New Capabilities
- `licensing`: Declares Qi's canonical license (PolyForm Internal Use 1.0.0) and the
  requirement that every file describing the project's license state it consistently.

### Modified Capabilities
<!-- None: no existing capability's REQUIREMENTS change. -->

## Impact

- Files changed: `SECURITY.md`, `AGENTS.md` (license-label prose).
- Files already updated this change records: `LICENSE`, `pyproject.toml`, `README.md`.
- Not changed: `openspec/changes/archive/**` (historical records of the prior MIT state).
- No code, API, dependency, or behavior change to the SDK.