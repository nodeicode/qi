# Design

## Context

The relicense from MIT to PolyForm Internal Use 1.0.0 is a legal/boilerplate
change already largely applied (see proposal.md — Why). This design covers the
remaining prose updates and the reasoning behind the machine-readable metadata
form. No SDK code or behavior is involved.

## Goals / Non-Goals

- **Goals**: Single, consistent statement of the license across every file that
  mentions it; `pyproject.toml` metadata that is valid PEP 621/SPDX for a
  non-standard license; historical archive records left intact.
- **Non-Goals**: Editing `openspec/changes/archive/**` (they record facts about the
  time they were written). Changing any SDK source, test, or runtime behavior.

## Decisions

- **`LicenseRef-` custom expression in `pyproject.toml`.** PolyForm Internal Use is
  not on the SPDX standard license list, so `license = "LicenseRef-PolyForm-Internal-Use-1.0.0"`
  is used (already applied). This is the PEP 621-correct way to express a
  non-SPDX license rather than mis-declaring MIT or Inventing a bare id.
  *Alternative considered:* bare `"PolyForm-Internal-Use-1.0.0"` without the
  `LicenseRef-` prefix — rejected because it is not a valid SPDX expression.
- **Prose labels name the license, not the family.** `SECURITY.md` and `AGENTS.md`
  get the explicit "PolyForm Internal Use 1.0.0" (or "PolyForm-Internal-Use")
  label in place of "MIT". *Alternative considered:* omitting a license label
  from prose entirely — rejected because the repo states its license in prose and
  the prior wording is now factually wrong.
- **Archives are read-only.** Edits would falsify the recorded history of when Qi
  was MIT. This matches the project's comment-hygiene posture (self-contained,
  factual comments).

## Risks / Trade-offs

- [Public repo under a "no redistribution" license is in tension] → The label in
  `AGENTS.md`/`SECURITY.md` maps each "public" claim to the actual license; no
  prose is added that overstates redistribution rights. Statements that Qi is
  public and secret-free remain accurate because they are about visibility and
  hygiene, not relicense terms.
- [A future writer re-introduces "MIT"] → Both edited files plus `README.md` and
  `pyproject.toml` are checked by the verification grep in tasks.md.

## Migration Plan

Already-migrated surfaces (`LICENSE`, `pyproject.toml`, `README.md`) need no further
action. This change only realigns the two remaining prose files. Rollback, if ever
needed, is a revert of those two label edits only — nothing else moves.

## Open Questions

None.