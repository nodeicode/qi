# licensing Specification

## Purpose

Qi is governed by the PolyForm Internal Use 1.0.0 license (source-available, internal use, no redistribution); every file that states the project's license shall name this license consistently, and no active file shall describe Qi as MIT-licensed.

## Requirements

### Requirement: Canonical license metadata

The repository SHALL declare the PolyForm Internal Use 1.0.0 license as its governing license in the licensing metadata surfaces of the project: the `LICENSE` file, the `pyproject.toml` license fields, and the `README.md` license section.

#### Scenario: Metadata surfaces name PolyForm

- GIVEN the repository's licensing metadata
- WHEN checking the `LICENSE` file, `pyproject.toml` license fields, and the `README.md` license section
- THEN each SHALL reference PolyForm Internal Use 1.0.0 and none SHALL reference MIT

### Requirement: Consistent license prose

Any active file that describes Qi's license SHALL state it as PolyForm Internal Use 1.0.0, and no active file SHALL describe Qi as MIT-licensed.

#### Scenario: Prose references are consistent

- GIVEN active project documentation describing Qi's license (e.g. `SECURITY.md`, `AGENTS.md`)
- WHEN searching for license descriptions in those files
- THEN every description SHALL name PolyForm Internal Use and none SHALL name MIT

#### Scenario: Archived change documents are exempt

- GIVEN `openspec/changes/archive/**` documents that describe the historical MIT state
- WHEN reviewing the archive
- THEN those records SHALL remain unchanged as historical documentation of the prior license
