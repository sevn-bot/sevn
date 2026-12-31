# Contributing to Sevn

Branch from `test` and open your PR against `test`. Only the repository's `test` branch is eligible for promotion to `main`. Keep both long-lived branches and use a merge commit for promotion.

Use the noreply address shown in your GitHub email settings if you want to keep your address private. Check `git var GIT_AUTHOR_IDENT` before committing. Follow [the security policy](../SECURITY.md) for private reports and fixture handling.

Run `make setup` and `make ci-fast` plus relevant platform tests. Include evidence for packaging changes and list any tests you could not run. Review changes to generated files and lockfiles alongside their source changes.
