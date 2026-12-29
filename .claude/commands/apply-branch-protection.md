---
description: "Configure the cuioss branch protection ruleset of one repository"
---

# apply-branch-protection

Apply cuioss organization branch protection rulesets to a single repository with interactive configuration.

## Workflow

1. **Select Repository**
   - Use `$ARGUMENTS` as repo name, or if "for this repo" use the current repository name
   - For this repository, the name is `cuioss-organization`

2. **Discover Available Checks**
   - Run `./branch-protection/setup-branch-protection.py --repo {repo-name} --list-checks`
   - Parse the JSON output to get available workflow job names

3. **Ask User for Required Status Checks**
   - Use AskUserQuestion with multiSelect=true
   - Offer the checks that end in `conclusion`: each one covers all jobs of its workflow
   - Only for a workflow without one, offer its build and analysis jobs. Never offer a job that does not run on every pull request, such as a deployment: a required check that does not report blocks the merge
   - Always include "None (no required checks)" option
   - Header: "Status checks"
   - Question: "Which status checks should be required to pass before merging?"
   - **Check name format depends on workflow type**:
     - **Reusable workflow callers** (target state): Check names are prefixed with the calling job name, e.g. `build / build (21)`, `build / build (25)`, `build / sonar-build`
     - **Inline workflows** (legacy): Check names are unprefixed, e.g. `build (21)`, `build (25)`, `sonar-build`
   - When migrating from inline to reusable workflows, the check names change. Use the prefixed names that the reusable workflow will produce, not the legacy names from `--list-checks`
   - The standard required check, per build workflow, is its always-green `conclusion` gate job (uniform across all build types):
     - Reusable **Maven build** → `build / conclusion`
     - Reusable **integration/E2E tests** → `integration-tests / conclusion` (and `e2e-tests / conclusion` if used)
     - Reusable **npm build** → `build / conclusion`
     - Reusable **pyprojectx verify** → `verify / conclusion`
   - The `conclusion` job always runs and reports the aggregate result, so it stays green when the gate skips a redundant push build and when only docs/config changed — whereas requiring individual job names blocks those PRs because skipped jobs never report status.
   - Legacy (pre-conclusion): Individual checks like `build / build (21)`, `build / build (25)`, `build / sonar-build`, or `verify / verify` block docs-only and gate-skipped PRs — migrate them to the matching `<job> / conclusion` check above.

4. **Ask User for Required Reviews**
   - Use AskUserQuestion
   - Header: "Reviews"
   - Question: "How many approving reviews should be required?"
   - Options:
     - "0 - No reviews required" - Direct pushes allowed for authorized users
     - "1 - One approval required (Recommended)" - Standard review workflow
     - "2 - Two approvals required" - Stricter review for sensitive repos

5. **Preview Changes**
   - Build command with overrides:
     ```
     ./branch-protection/setup-branch-protection.py --repo {repo-name} --diff \
       --required-checks "{comma-separated-checks}" \
       --required-reviews {0|1|2}
     ```
   - If no checks selected, use `--required-checks ""`
   - Parse the JSON output to identify the action needed

6. **Display Configuration Summary**
   - Show the ruleset that will be created/updated:
     ```
     Repository: cuioss/{repo-name}

     Branch Protection Ruleset: main-branch-protection
     - Target: main branch
     - Bypass: cuioss-release-bot
     - Prevent deletion: Yes
     - Block force pushes: Yes
     - Required reviews: {N}
     - Required status checks: {list or "None"}
     ```

7. **Confirm Application**
   - Use AskUserQuestion: "Apply this branch protection ruleset?"
   - Options: "Yes, apply" / "No, cancel"

8. **Apply Changes**
   - If confirmed, run with the same overrides:
     ```
     ./branch-protection/setup-branch-protection.py --repo {repo-name} --apply \
       --required-checks "{comma-separated-checks}" \
       --required-reviews {0|1|2}
     ```
   - Report success or any warnings from the script

## Arguments

- `$ARGUMENTS` - Repository name or "for this repo"

## Example Usage

```
/apply-branch-protection                    # Select repo interactively
/apply-branch-protection cui-java-tools     # Configure and apply to cui-java-tools
/apply-branch-protection for this repo      # Configure and apply to current repo
```

## Script Location

The setup script is located at: `branch-protection/setup-branch-protection.py`

Config file: `branch-protection/config.json`

## CLI Arguments

```
--repo NAME           Target repository
--list-checks         List available workflow checks (JSON output)
--diff                Preview changes (JSON output)
--apply               Apply the ruleset
--required-checks     Comma-separated list of required checks (empty string for none)
--required-reviews    Number of required reviews: 0, 1, or 2
```

## Base Ruleset (always applied)

From `config.json`:
- **Name**: main-branch-protection
- **Target**: main branch
- **Bypass Actor**: cuioss-release-bot (GitHub App)
- **Rules** (always):
  - Prevent deletion
  - Block force pushes
- **Rules** (configurable):
  - Required reviews (0, 1, or 2)
  - Required status checks (user-selected or none)
- **Status check options** (from config):
  - `strict_required_status_checks_policy`: Require branches to be up to date before merging
  - `do_not_enforce_on_create`: Skip enforcement when branch is first created
