# Contributing to Sevn

Branch from `test` and open your PR against `test`. Only the repository's `test` branch is eligible for promotion to `main`. Keep both long-lived branches and use a merge commit for promotion.

Use the noreply address shown in your GitHub email settings if you want to keep your address private. Check `git var GIT_AUTHOR_IDENT` before committing. Follow [the security policy](../SECURITY.md) for private reports and fixture handling.

Run `make setup` and `make ci-fast` plus relevant platform tests. Include evidence for packaging changes and list any tests you could not run. Review changes to generated files and lockfiles alongside their source changes.

## Dependabot updates

Review dependency PRs against `test`. Minor and patch releases are grouped weekly.
Read release notes for major versions and check the affected builds before merging.
The Python host uses the `evals` extra of `pydantic-ai-slim` so that the upstream
package selects its matching evaluation library. Keep those versions together.

The required `mergecraft review` check verifies Dependabot provenance without
sending a bot PR to a model. It checks the current head of a same-repository
PR into `test`, a single GitHub-verified Dependabot commit based on the integration
history, and outstanding change requests. It grants no GitHub approval and never
merges. CI, dependency review and secret scanning still apply.

For an existing PR created before this workflow landed, review the diff and
ask Dependabot to rebase with `@dependabot rebase`. Re-running an old workflow
uses its original definition. After a maintainer edits the branch, review the
new head manually. A change request made after validation requires a fresh
review before merging.
