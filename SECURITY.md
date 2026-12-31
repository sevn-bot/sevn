# Reporting security issues

Use [GitHub private reporting](https://github.com/sevn-bot/sevn/security/advisories/new) when available. If the form is unavailable, ask the maintainer for a private channel without disclosing any details in a public issue. Include the affected commit, expected behavior, impact and a minimal example with synthetic data. Never attach credentials, pairing tickets, personal transcripts or unfiltered logs.

Revoke any exposed credential immediately, review service usage and replace it in every dependent deployment. Deleting a file leaves its Git history accessible. Coordinate any history rewrite with maintainers and fork owners.

## Contributor safeguards

Use synthetic protocol fixtures. Keep signing keys, local environment files and captured sessions outside the repository. Pull requests and workflow artifacts are public. Same-repository changes may be reviewed by external model providers via mergeCraft. Review the diff before pushing.

## Maintainer setup

Enable **Dependency graph** in [repository security settings](https://github.com/sevn-bot/sevn/settings/security_analysis) and confirm the native dependency review runs. Pull requests always scan the checkout for high and critical vulnerabilities with Trivy, including development dependencies. When the GitHub dependency graph API is available, GitHub also reviews the dependency diff. Use an administrator's GitHub CLI login with repository administration, environment, Actions and security write access. From a reviewed checkout, run:

```sh
GH_TOKEN="$(gh auth token)" python3 .github/scripts/repository_policy.py --apply
```

This targets only `sevn-bot/sevn`. It protects `test` and `main`, restricts version tags to admins and prevents replacing or deleting them, configures two reviewed environments, enables private reporting and Dependabot alerts and updates, enables secret scanning and push protection, and limits default workflow permissions. It stops on API errors or conflicting controls. Check the output and rerun after resolving missing permissions. Without `--apply` it checks rulesets only. GitHub may hide bypass lists from non-admin tokens.

- Verify all required check names on the integration PR before enabling enforcement. The promotion PR must come from this repository's `test` branch. The first promotion uses the PR's `Promotion source` check. Manually confirm its head and source. After that promotion, rerun setup to add the trusted base branch check, `Merge source (test only)`. The daily audit detects a missing migration.
- Keep the default branch on `test` until promotion. If switching to `main`, update installation instructions and keep weekly dependency updates targeting the integration branch.
- With no provider credentials, an independent approval of the current commit from @alexhawat is required. Rerun the review job after approval. For maintainer-authored PRs, configure a provider before enforcing this gate.
- Move the five Apple credentials listed in the [README](README.md) to `macos-signing` and remove repository-level copies after verification. Require review for the `main` branch on that environment and for `v*` tags on `release`. A macOS artifact is public for one day. Only approve builds intended for distribution. Before tagging a release, set the intended host version and verify the exact main commit passed CI.
- Review collaborators, apps, deploy keys, webhooks, secret scope and alert backlogs in GitHub settings. Remove stale access after establishing ownership. Check CodeQL results and the scheduled security sweep. Avoid overlapping default and advanced CodeQL setups.
