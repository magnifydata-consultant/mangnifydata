# Contributing to MagnifyData

Thank you for your interest in contributing to MagnifyData Open Source.

Please read this guide before opening an issue or proposing a change. It
explains how to report problems, suggest improvements, and work with the
project's contribution process.

## 1. Start with an issue

For a bug, documentation correction, or feature proposal, check the
existing issues first. If there is no matching issue, open one and
describe:

-   what you expected to happen;
-   what happened instead;
-   the steps needed to reproduce the problem;
-   the MagnifyData release and environment you are using;
-   relevant, redacted error messages or logs.

For a feature request, explain the problem it solves and the expected
user outcome. A discussion before implementation can help avoid work
that does not fit the project's scope.

## 2. Before submitting a change

-   Keep changes focused and explain their purpose.
-   Follow the existing structure and conventions in the affected part
    of the project.
-   Update user-facing documentation when behaviour, setup,
    configuration, or limitations change.
-   Add or update tests for changed behaviour where practical.
-   Avoid unrelated refactoring in a bug fix or small feature.
-   Do not claim support for a connector, deployment mode, or capability
    unless it is implemented and tested.

If a proposed change affects security, credentials, permissions, AI data
handling, or access to source systems, raise that explicitly in the
issue before implementation.

## 3. Development and testing

Use the repository's current development instructions and supported test
commands. Do not assume that the end-user Docker setup is the complete
contributor development environment.

The project's continuous-integration workflow is intended to check the
application and user-interface test suites, scan for accidentally
committed secrets, audit Python dependencies, run static security
analysis, and scan the built container image for high- and
critical-severity vulnerabilities.

Before requesting review:

1.  Run the relevant tests for the code you changed.
2.  Add regression coverage for a bug where practical.
3.  Check that documentation matches the actual behaviour.
4.  Review your changes for credentials, tokens, connection strings,
    private data, and local environment files.
5.  Include the tests you ran and any tests you could not run in your
    pull request.

A passing automated workflow is useful evidence, but it does not replace
review or testing in the environment where a feature will be used.

## 4. Pull requests

A pull request should include:

-   a concise description of the problem and the proposed change;
-   a reference to the related issue, if one exists;
-   a summary of user-visible behaviour changes;
-   the tests performed and their results;
-   screenshots or sample output when they materially help explain a UI
    or documentation change.

Keep each pull request focused so that reviewers can understand and
verify it.

Do not include secrets, customer data, production extracts, private
logs, or other sensitive material. Redact diagnostic output before
sharing it.

## 5. How contributions are incorporated

MagnifyData uses a single primary application codebase. The public Open
Source repository is generated from that codebase for release; it is not
the independent development source.

As a result, a community contribution accepted for the Open Source
edition may be ported by the maintainers into the primary codebase and
included in a later generated release. Please discuss substantial
changes with the maintainers before investing in implementation,
particularly changes that affect shared application behaviour or the
boundary between Open Source and Enterprise functionality.

Do not assume that a pull request will be merged directly into the
generated repository or appear in the next release.

## 6. Scope and compatibility

MagnifyData Open Source is a single-user, local deployment.
Contributions should respect the edition's documented capabilities and
security boundaries.

When proposing a feature, identify whether it belongs in the Open Source
edition or requires capabilities outside its scope, such as multi-user
access, advanced security controls, or transformation and data-layer
functionality.

Avoid introducing dependencies on Enterprise-only modules or services
into the Open Source package.

## 7. Security issues

Do not report a suspected vulnerability by publishing credentials,
personal information, customer data, or a working exploit in a public
issue.

Use the project's designated private security-reporting channel if one
is published. Otherwise, contact the maintainers privately before
disclosing sensitive technical details publicly. See
[SECURITY.md](SECURITY.md) for the project's security guidance.

## 8. Contributor rights and agreements

By submitting code, documentation, or other material, you confirm that
you have the right to contribute it and that it does not knowingly
infringe another party's rights.

The project may require a contributor agreement or other contribution
terms before accepting or incorporating a contribution. Follow the
instructions published by the maintainers for the repository and the
release you are contributing to. Do not assume that submitting a pull
request alone grants the project every right it may need to redistribute
the contribution.

For questions about licensing or contribution terms, ask the maintainers
before submitting substantial work.

## 9. Be respectful

Keep discussions constructive, specific, and welcoming. Focus feedback
on the work and its technical merits. Explain disagreements clearly and
respect the time of other contributors and maintainers.

Thank you for helping improve MagnifyData.
