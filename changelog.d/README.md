# Changelog fragments

Every pull request adds its changelog entry here, as a file of its own, instead of
editing [CHANGELOG.md](../CHANGELOG.md). At release,
[towncrier](https://towncrier.readthedocs.io) turns the files into the new version's
section of `CHANGELOG.md` and deletes them. No two pull requests edit the same file,
so open pull requests no longer conflict over the changelog.

## Writing one

One file per change, directly in this folder, named after the pull request:

```
changelog.d/<PR>.<type>.md
```

- **`<PR>`** is the pull request's number; the entry ends in `(#<PR>)`. Open the
  pull request first, then add the fragment. Without a pull request, use
  `+<name>.<type>.md` (any name without dots or spaces); that entry carries no
  reference. A second change of the same type in one pull request is
  `<PR>.<type>.1.md`.
- **`<type>`** is the bullet's prefix, in lowercase, as for commits in
  [CONTRIBUTING.md](../CONTRIBUTING.md): `api` (interface change), `enh` (new
  feature), `bug` (fix), `perf` (speed or memory), `sec` (security, rendered as
  `SECURITY:`), `dep` (third-party dependencies), `build`, `maint`, `upstream`,
  `tst`, `doc`, `ci`. A release lists them in this order.
- **The text is the bullet without `- ENH: ` and without `(#<PR>)`**, which come
  from the file name. Write it on one line or several; it is wrapped at 80
  columns when rendered.

```sh
printf 'Django 5.2.18\n' > changelog.d/1411.dep.md
```

## Style

Keep to these so entries stay uniform. The fragment check enforces the ones
marked (checked).

- One bullet per change a user, operator or downstream developer would notice,
  at most about 200 characters including its `- TYPE: ` prefix and the
  `(#<PR>)` reference (checked). No bullet or prefix of your own (checked).
- Say what changed and, if useful, why. Settings, public functions and classes
  may be named in backticks.
- No trailing period (checked).
- Small related fixes may share one bullet.

A pull request with nothing anyone would notice (a refactoring, a test-only change,
a fix to an old entry) takes the `no-changelog` label instead.

## Previewing

```sh
uvx towncrier build --draft --version 1.75.0
python .github/check_changelog_fragments.py
```

The first prints the section the fragments would make, without changing anything.
The second checks the fragments against the style (with file arguments, just
those). It needs Python 3.11 or later, or `tomli` on Python 3.10.

## Releasing

On a release branch off `main`:

```sh
uvx towncrier build --yes --version 1.75.0 --date "$(date -u +%F)"
```

That writes the `# 1.75.0 (YYYY-MM-DD)` section at the top of `CHANGELOG.md` and
`git rm`s the fragments. Commit, open the release pull request, and tag the merge
commit `1.75.0`: the package takes its version from the tag.

Pushing the tag creates the [release page](../../../releases) on GitHub, titled
`v1.75.0`, with that section as its notes (the `Release` workflow,
`.github/workflows/release.yml`, and `.github/release_notes.py`). The workflow
fails if `CHANGELOG.md` at the tag has no section for the version, so tag only
after the release pull request is merged. Check that the page is there.

## Checks

The `Changelog fragment` check fails a pull request into `main` that adds no
fragment or edits `CHANGELOG.md` directly. A release pull request, which edits
`CHANGELOG.md` and deletes fragments, passes. The `no-changelog` label lifts both
rules, but the fragments a pull request adds or changes are always checked.

The layout is set in `[tool.towncrier]` in `pyproject.toml`, the heading and
bullets in [template.md.j2](template.md.j2), and the style the check enforces in
`[tool.changelog-fragments]`. The check itself,
`.github/check_changelog_fragments.py`, and the workflow that runs it,
`.github/workflows/changelog.yml`, are the same in every repository that keeps
its changelog this way; change them in all of them together.
