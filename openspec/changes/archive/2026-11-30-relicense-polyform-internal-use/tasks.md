# Tasks

## 1. Lexing remaining prose references

^- [x] 1.1 grep the whole repo for standalone license references and confirm the only
      remaining active "MIT" mentions are `SECURITY.md` and `AGENTS.md`; verify the
      grep output matches that exact set (expect `openspec/changes/archive/**` as the
      only other hits, which are exempt).

## 2. Update license prose

^- [x] 2.1 Edit `SECURITY.md` so its opening line names PolyForm Internal Use 1.0.0 in
      place of "MIT-licensed" and verify `grep -in "MIT" SECURITY.md` returns nothing.
^- [x] 2.2 Edit `AGENTS.md` so the line naming Qi drops the "MIT" label in favor of
      PolyForm Internal Use and verify `grep -in "MIT" AGENTS.md` returns nothing
      except as a substring of unrelated words if any.

## 3. Consistency verification

^- [x] 3.1 Run a repo-wide grep for whole-word/license "MIT" across all active (non-archive)
      tracked files and verify the only matches are substrings of unrelated words
      (e.g. `commit`, `submit`, `emit`); confirm `LICENSE`, `pyproject.toml`,
      `README.md`, `SECURITY.md`, `AGENTS.md` all name PolyForm.
^- [x] 3.2 Run `openspec validate` on the change and fix any planning-artifact errors, then
      confirm the change validates clean.

## Workflow follow-up

- Run `openspec sync specs` to fold the delta spec into the main `licensing` spec, then `openspec validate`.
- Archive the change with `openspec change archive relicense-polyform-internal-use`.
- Verify the archived result and full test/lint status.
- Commit the result as a single conventional commit (`ci(license): ...`), since the
  user requested one clean commit after archiving.