# MagnifyData Features

MagnifyData is a self-hosted data intelligence application that helps
you discover, assess, understand, document, and ask questions about data
in your own systems.

This document describes the **Open Source edition**. It separates
included capabilities from features that are not part of this edition,
so users can understand its boundaries before deployment.

> **Release status:** The internal release notes record the Open Source
> edition as a preview. Core release checks and feature work have been
> completed, including a fresh-database page walk and later updates to
> local landing and run permissions. Final validation on a user's own
> deployment should still be completed before treating a particular
> build as production-ready. Check the `FEATURES.md` shipped with the
> exact release you download.

## 1. Feature overview

  -----------------------------------------------------------------------
  Area                                Open Source edition
  ----------------------------------- -----------------------------------
  Deployment                          Self-hosted with Docker Compose

  Workspace model                     One workspace

  User model                          Single local user; sign-in disabled
                                      by default

  Metadata database                   PostgreSQL

  Vector search support               pgvector

  Verified database sources           PostgreSQL and MySQL

  Local data landing                  Parquet, CSV, and Iceberg

  AI                                  Supported local models or hosted
                                      providers using your own
                                      credentials

  Discovery and catalog               Included

  Profiling and relationships         Included

  Data quality                        Manual runs

  Business glossary and semantic      Included
  understanding                       

  Metrics and facts                   Included

  Ask MagnifyData                     Included, subject to the answer
                                      limitations below

  Documentation generation            Included

  Data Explorer                       Included; configurable for live
                                      sources or local landed files
  -----------------------------------------------------------------------

Availability of individual connectors, providers, and models can depend
on the release and its configuration.

## 2. Discover and catalog data

Connect MagnifyData to a supported database and discover its structure.

Included capabilities:

-   Create and test source database connections.
-   Discover schemas, tables, and columns.
-   Capture data types and available key information.
-   Build a searchable catalog of discovered data assets.
-   View technical details and available business descriptions.
-   Identify schema changes through the available metadata.

PostgreSQL and MySQL are the database connections identified as verified
against real servers in the project documentation. Do not assume that
other database types are production-ready unless the release explicitly
marks them as supported.

## 3. Profile data

MagnifyData can profile connected data and store the results in its
metadata repository.

Profiling includes measurements such as:

-   Row counts.
-   Null and completeness statistics.
-   Distinct-value counts.
-   Numeric statistics where applicable, such as minimum, maximum,
    average, and distribution-related measures.
-   Other supported column-level profile measurements.

Profiling reads the connected source data to calculate results. The
profile results are stored by MagnifyData; the metadata repository is
not a replacement data warehouse.

Profiling runs are started manually. Starting a run is restricted to the
administrator; other users, where applicable in a configured mode, can
view results without starting runs.

## 4. Discover relationships

MagnifyData identifies relationships using information available from
the source database and supported inference.

This includes:

-   Relationships declared through database keys and constraints.
-   Suggested relationships inferred from column names and supported
    patterns.
-   Review of suggested relationships.
-   Confirmation or rejection of suggestions.

Inferred relationships are suggestions, not proof of a business
relationship. Review them before relying on them in business definitions
or analysis.

## 5. Assess data quality

The Open Source edition supports data-quality rules and manual
evaluation.

You can use it to:

-   Review available data-quality checks.
-   Run supported checks manually.
-   Inspect recorded results and issues.
-   Use profiling and source metadata to understand potential quality
    problems.

Scheduled quality runs, automated alerting, and monitoring workflows are
not included in this edition.

## 6. Build business understanding

MagnifyData provides features for organizing technical metadata into
business context.

Included capabilities cover:

-   Suggested and reviewed descriptions for tables and columns.
-   Business glossary terms and links to data assets.
-   Business domains and semantic information.
-   Metrics and metric values.
-   Facts and supporting evidence.
-   Human review of generated or inferred suggestions.

AI-generated suggestions should not automatically be treated as approved
business definitions. Review and confirm information where business
accuracy matters.

## 7. Ask MagnifyData

Ask MagnifyData lets users ask natural-language questions using the
business context and evidence available in the workspace.

It can use supported facts, metrics, glossary information, and retrieval
capabilities to help answer questions.

### Important answer limitations

The Open Source edition does not provide unrestricted natural-language
querying over arbitrary business questions.

The documented limitations include:

-   Fact-based answers do not provide arbitrary row-level listings or
    filters.
-   Questions that require unsupported joins or cross-table fact answers
    may be declined.
-   It does not automatically follow a relationship to another table to
    find a missing concept.
-   Profile and analytical facts are refreshed when the relevant
    profiling or extraction work is run again; they are not generally
    refreshed on demand.
-   Multi-turn conversational memory is not included.
-   Document RAG and automated answer-quality evaluation are not
    included.

When MagnifyData cannot answer a question from the available supported
evidence, it may decline rather than invent an answer. Treat that
refusal as a signal that the required business context or fact may not
yet exist.

## 8. Generate documentation

MagnifyData can generate documentation from discovered metadata and the
business context available in the workspace.

The documented Open Source scope includes solutioning and
governance-oriented documents, such as:

-   Current-state assessment.
-   Data architecture and mapping.
-   Data dictionary.
-   Data asset inventory.
-   Metadata coverage.
-   Data profiling and quality assessment.
-   Data quality rules and issue information.
-   Business glossary.
-   Data lineage within the supported scope.
-   Data classification and personal-data information.
-   Data contracts.
-   AI exposure and readiness-related assessments.

The generated content is limited by the evidence available to
MagnifyData. Missing information should be identified as missing or
requiring confirmation rather than presented as fact.

The exact document catalogue can vary by release. Use the Documents area
in the application and the release notes to confirm which document types
are available in your build.

## 9. Explore data with the SQL Explorer

The Data Explorer provides a SQL workbench for supported source data.

Documented capabilities include:

-   Browse connections, schemas, tables, and columns.
-   Use a SQL editor with syntax highlighting and schema-aware
    assistance.
-   Run supported queries and inspect results.
-   View query messages and execution history.
-   Save queries and export results to CSV.
-   Choose a result row limit.

The Explorer supports a configured source mode for live PostgreSQL and
MySQL databases, using a read-only database session with a query
timeout. It can also be configured to read local landed files.

**Query restrictions:** the documented Explorer behavior is read-only,
one `SELECT` against one table at a time. Joining multiple tables in a
single Explorer query is not supported. Results are not masked by the
Explorer; real values may be shown. Use source database permissions and
appropriate data-handling controls.

The Explorer is configurable and may be disabled by default in a
deployment.

## 10. Local data landing

The Open Source edition supports manually initiated landing of source
data to files on the local machine.

Supported formats documented for this workflow:

-   Parquet
-   CSV
-   Iceberg

Landed files are kept in the persistent `byod_data` directory in the
Open Source deployment. The Explorer can be configured to query the
landed copy.

The following are not included:

-   Landing into another database as a target.
-   The full edition's Raw data layer.
-   Encryption-on-landing workflows.
-   Transformation pipelines and governed data layers.
-   Database-to-database ingestion.

Manual runs are administrator-controlled.

## 11. AI integrations

MagnifyData supports AI-assisted workflows through supported local
models or hosted AI providers configured with the user's own
credentials.

AI can assist with tasks such as:

-   Business and semantic suggestions.
-   Glossary and metadata enrichment.
-   Documentation generation.
-   Search and retrieval.
-   Natural-language question answering.

AI capabilities depend on the provider, model, credentials, and local
resources available. A local model can keep inference within the user's
environment. When a hosted provider is used, information included in
prompts is sent to that provider.

Do not assume that every model or provider is supported in every
release. Check the release configuration and connector documentation.

## 12. Not included in the Open Source edition

The following capabilities belong to the full edition and are not part
of the Open Source scope described by the project specification.

  Capability                                              Availability
  ------------------------------------------------------- --------------
  Multiple users and role-based administration            Not included
  Multiple workspaces / multi-tenancy                     Not included
  Google or Microsoft single sign-on                      Not included
  Advanced data masking and access-policy enforcement     Not included
  Encryption, deletion, and quarantine workflows          Not included
  Database-to-database target ingestion                   Not included
  Full transformation and data-layer workflows            Not included
  Scheduling and automated alerts                         Not included
  Remote file locations such as SFTP, S3, Azure, or GCS   Not included
  Cloud and SaaS source integrations                      Not included
  Merge and master-data-management workflows              Not included
  Reference packs                                         Not included
  RAID log                                                Not included
  Document RAG and multi-turn conversational memory       Not included

The Open Source edition is designed for one local user and one
workspace. It should not be exposed as a shared, multi-user service.

## 13. Supported source and feature status

The project references PostgreSQL and MySQL as verified database
sources. Local file landing supports Parquet, CSV, and Iceberg.

For every other connector or optional integration, check the status
displayed by the application and the documentation included in the exact
release. A connector appearing in code or in a selection list does not
by itself establish that it has been verified.

The application distinguishes between capabilities that are ready, in
preview, or not available. Use those in-product status descriptions
rather than assuming every listed technology is fully supported.

## 14. Choosing the right edition

Choose the **Open Source edition** when you want to:

-   Run MagnifyData locally.
-   Work with one workspace and one local user.
-   Discover and profile supported databases.
-   Build business context, metrics, and facts.
-   Generate available documentation.
-   Ask questions using supported evidence.
-   Land data to local files in supported formats.

The Open Source edition is not intended for organizations that require
multi-user administration, SSO, advanced access controls, automated
orchestration, database-to-database pipelines, or the full
transformation and governance feature set.

------------------------------------------------------------------------

## 15. Related documentation

-   `README.md` --- product overview and installation.
-   `GETTING_STARTED.md` --- first-time setup and initial workflow.
-   `ARCHITECTURE.md` --- system components and data flow.
-   `CONFIGURATION.md` --- application configuration.
-   `CONNECTORS.md` --- source connection details.
-   `DEPLOYMENT.md` --- deployment and operations.
-   `SECURITY.md` --- security considerations.
-   `CONTRIBUTING.md` --- contribution guidelines.

**Feature principle:** MagnifyData should make clear what it has
measured, what it has inferred, what a person has reviewed, and what is
not available in the current edition.
