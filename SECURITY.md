# Security

MagnifyData Open Source is designed for a single user working locally on
one machine. Its default deployment is intentionally limited to the
local computer. It is not designed to be exposed directly to the
internet or shared as a multi-user service.

This document describes the security boundaries and practical
precautions for the Open Source edition.

## 1. Deployment and access

-   The standard Docker deployment binds the application to `127.0.0.1`
    and uses port `5001` by default.
-   The standard Open Source configuration has no sign-in. The person
    using the local machine has administrator access.
-   The edition supports one workspace and one local user; it does not
    provide multi-user roles, single sign-on, or multi-tenant access
    controls.

**Do not expose the application to a public network or shared LAN in the
standard configuration.** Do not change the bind address, publish the
service through a reverse proxy, or otherwise make it remotely reachable
unless you have independently designed and reviewed suitable
authentication, authorization, network restrictions, and operational
safeguards.

Anyone who can use the machine and reach the local application may be
able to use its administrator capabilities. Protect the computer with
its own operating-system account and access controls.

## 2. Secrets and configuration files

The setup script creates `.env.open` and generates values used by the
local deployment, including the database password, credential key, and
session key.

-   Keep `.env.open` private. Do not commit it to source control, upload
    it to public issue trackers, or share it in support requests.
-   Do not share database passwords, connection strings, API keys, or
    other credentials.
-   Keep a protected backup of `.env.open`. The credential key is
    required to read saved connection passwords. If the key is lost or
    changed, saved passwords may no longer be usable.
-   Keep the original `.env.open` when upgrading. The setup process
    creates it once; do not delete it or generate replacement secrets as
    part of a routine upgrade.
-   Restrict access to backups and copies of the configuration file.

If you believe a secret has been exposed, treat it as compromised and
take the appropriate steps with the system or provider that issued it.

## 3. Source database connections

MagnifyData connects to databases using credentials supplied when a
connection is configured. Use a dedicated source account with the least
privileges needed for the discovery, profiling, and other operations you
intend to run.

Review the permissions granted to each account in the source database
itself. Do not assume that running MagnifyData locally makes a broadly
privileged database account safe.

Connection tests and database access depend on the network and
permissions configured in your environment. Avoid broad firewall or
database access rules; allow only the required hosts and ports.

## 4. Data Explorer

The Data Explorer can display actual source data. In its live-source
mode, it connects to PostgreSQL or MySQL source databases.

Its query restrictions include:

-   read-only query execution;
-   one `SELECT` statement against one table;
-   no joins;
-   a 30-second query timeout.

These restrictions do not hide sensitive values. **Column masking is not
available in this edition's Data Explorer.** Real values may be
displayed to the local user. Only enable and use the Explorer against
data you are authorized to access, and consider the sensitivity of the
source tables before connecting them.

The Explorer can also be configured to read locally landed files.
Protect the local files and the machine that stores them.

## 5. AI providers and data handling

AI features can use a hosted provider configured with your own API key,
or a local model service such as Ollama.

-   When a hosted provider is configured and an AI feature sends
    information to it, that information is processed by the selected
    provider under its terms and policies.
-   A local Ollama configuration runs inference on the local machine for
    that request. This does not mean every MagnifyData feature is
    automatically local; check the selected AI configuration before
    using it.
-   Treat provider API keys as secrets. Do not place them in source
    control or share them publicly.
-   Review workspace AI settings before enabling AI access to real data
    values or classified information.

AI access is controlled by workspace settings. In a new workspace, AI is
off initially. Classified data is excluded from Ask by default. Enabling
AI or allowing real data values or classified data to be used by Ask
requires administrator action.

Do not send information to an AI provider unless you are authorized to
share it with that provider. Review the provider's current data-handling
terms and your organization's requirements.

## 6. Data storage and backups

The local deployment stores application metadata in its PostgreSQL
database. Files landed by the application are stored in the local
`byod_data/` directory. Docker also maintains persistent database
storage in a dedicated volume.

Protect all of these assets:

-   `.env.open`, including the credential key;
-   the PostgreSQL database and its Docker volume;
-   the `byod_data/` directory and any exported files;
-   backup copies and any machines or storage locations holding them.

Back up the database and keep the matching credential key with the
backup in a separate, protected location. Without the original key,
saved connection passwords in a restored database cannot be read. Back
up `byod_data/` separately if you need to preserve the landed file
copies.

Store backups with access controls appropriate to the sensitivity of the
data. Do not assume that local files, Docker volumes, or backups are
encrypted at rest.

## 7. Security features not included

The Open Source edition does not include several advanced security and
governance capabilities available in the full product, including:

-   column or data masking;
-   advanced encryption and data deletion controls;
-   quarantine workflows;
-   multi-user roles and permissions;
-   single sign-on;
-   multi-tenant isolation.

Do not treat the absence of these controls as a substitute for security
controls in your source systems, operating system, network, or hosting
environment.

## 8. Reporting a security concern

Please do not publish secrets, personal data, connection strings, or
exploitable details in a public issue.

For a suspected vulnerability, share only the information needed to
describe the concern through the project's designated private
security-reporting channel, if one is provided. If no private channel is
published, contact the project maintainers privately before disclosing
technical details publicly.

## 9. Before using MagnifyData

-   [ ] Keep the application bound to localhost.
-   [ ] Protect the computer with operating-system access controls.
-   [ ] Keep `.env.open` private and retain a secure backup.
-   [ ] Use least-privilege credentials for source databases.
-   [ ] Review what data the Data Explorer can display before connecting
    a source.
-   [ ] Review AI provider settings before sending data to a hosted
    service.
-   [ ] Protect the PostgreSQL data, `byod_data/`, exports, and backups.
-   [ ] Confirm that the edition's limitations are appropriate for your
    use case.

MagnifyData Open Source is provided under its project license. You are
responsible for evaluating whether its deployment and controls meet your
security, privacy, and compliance requirements.
