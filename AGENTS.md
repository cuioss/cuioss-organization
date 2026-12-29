# AGENTS.md

The infrastructure repository of the cuioss organization: reusable GitHub Actions workflows for builds and releases,
scripts that apply repository settings and branch protection to the cuioss repositories, and the documentation of the
release and review GitHub Apps (`docs/cuioss-release-bot.adoc`, `docs/cuioss-review-bot.adoc`), the secrets
(`docs/Secrets.adoc`) and the automated PR reviewers (`docs/automatic-review/`). Organization-wide community health
files live in `cuioss/.github`.

## Build (pyprojectx)

- Full verification (compile, quality gate, tests): `./pw verify`
- Single steps: `./pw compile` (mypy), `./pw quality-gate` (ruff), `./pw test` (pytest), `./pw clean`
- One module: `./pw verify workflow` (`.github/actions/`, `workflow-scripts/`) or `./pw test repo-admin`
  (`repo-settings/`, `branch-protection/`)

## Repository Administration Scripts

They change settings of live repositories and need Python 3.10+ and a `gh` login with admin access. Preview with
`--diff`, then apply with `--apply`; both take `--repo <name>`:

- `./repo-settings/setup-repo-settings.py --repo <name> --diff`
- `./branch-protection/setup-branch-protection.py --repo <name> --diff`
- `./repo-settings/verify-org-integration.py --repo <name> --diff` (repo-level secrets that belong to the organization,
  duplicate community health files)

`setup-repo-settings.py` without `--repo` applies the settings to every repository listed in its `config.json`, or to
the whole organization when the list is empty, without asking.

## Reusable Workflows

`docs/Workflows.adoc` describes each workflow. Read the section before changing one: several designs (the release
guard, the separate GitHub Packages deploy workflow, the Dependabot sweeper) exist for reasons stated there. Callers
pass secrets explicitly, never with `secrets: inherit`.

## Git Workflow

This applies to this repository and to all consumer repositories. `main` is protected. Never push to it directly.

1. Create a branch (`feature/`, `fix/` or `chore/` prefix): `git checkout -b <branch-name>`
2. Commit: `git add <files> && git commit -m "<message>"`
3. Push: `git push -u origin <branch-name>`
4. Open the PR: `gh pr create --repo cuioss/<repo> --head <branch-name> --base main --title "<title>" --body "<body>"`
5. Wait for CI and the automated review: `gh pr checks --watch`
6. Read the review comments, both inline (`gh api repos/cuioss/<repo>/pulls/<pr-number>/comments`) and summary
   (`gh pr view <pr-number> --comments`). For each one:
   - clearly valid and fixable: fix it, commit, push, reply explaining the fix, and resolve the comment
   - disagree or out of scope: reply explaining why, then resolve the comment
   - uncertain (not 100% confident): ask the user before acting

   Every comment gets a reply (the fix, or the reason for not fixing) and is resolved.
7. Do not enable auto-merge unless the user explicitly asks. Wait for their approval.
8. After the merge: `git checkout main && git pull`

## Action Reference Pinning Rules

Every `uses:` reference in workflows and actions is SHA-pinned with a version comment. Verify every reference before
committing.

A `repository: cuioss/cuioss-organization` checkout's `ref:` selects which revision of `workflow-scripts/` runs, so it
is executed code and follows the same rules as an executed `uses:` ref.

### Internal references (cuioss/cuioss-organization)

- A full 40-character SHA with a version comment: `@<sha> # v<version>`. Never a tag (`@v0.3.5`) or a branch
  (`@main`): a consumer pins us at a SHA, and a mutable ref inside that commit would change the code they execute.
- Two internal SHAs coexist by design. Do not reconcile them:
  - Executed refs in `.github/workflows/reusable-*.yml` (the composite-action `uses:` pins and the `ref:` of the
    `workflow-scripts` self-checkout) share one SHA. At a release it is the release commit, the parent of the tagged
    commit, because a commit cannot contain its own SHA. Between releases it may be an unreleased `main` commit,
    marked `# unreleased`; the release rewrites those before tagging.
  - Consumer-facing refs (docs, `docs/workflow-examples/`, README, commented usage examples) point at the release tag.
- A new or changed executed reference uses the SHA of the others of its kind.
- Adding a composite action means repinning all executed internal refs together, to a `main` commit that contains it.
- Never edit a self-checkout `ref:` on its own; it moves with the executed `uses:` refs.
- Dependabot ignores the `cuioss/cuioss-organization` actions, because it would set them to the newest `main` commit.

### External references (actions/checkout, actions/setup-java, ...)

- SHA-pinned with a version comment.
- An action already used in the repository keeps the same SHA and version as the existing uses; grep first.
- For a new action, take the SHA of its latest release:
  `gh api repos/{owner}/{action}/releases/latest --jq '.tag_name'`

### Verification before committing workflow changes

- `python3 workflow-scripts/check-internal-pinning.py` fails on an executed reference that is not a full SHA, a
  self-checkout without `ref:`, or executed refs in `reusable-*.yml` that differ. It also runs with `./pw verify`, and
  blocks the release before tagging.
- `grep -rn 'cuioss-organization' .github/ docs/ --include='*.yml' --include='*.adoc'` shows at most two SHAs: the
  executed one and the consumer-facing one (which `dependabot-auto-merge.yml` also carries, as this repository's own
  consumer).
- For every external action you touched, grep that the same SHA is used everywhere.
