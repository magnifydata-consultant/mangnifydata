# MagnifyData Architecture

This document describes the architecture of the MagnifyData Open Source
edition: its main components, how they work together, and how data moves
through the system.

It is written for users, developers, and contributors who want to
understand the system before deploying or extending it.

## 1. Architecture at a glance

MagnifyData is a self-hosted data intelligence application. It connects
to external data sources, builds and stores metadata about those
sources, and uses that metadata to support discovery, profiling,
business understanding, documentation, and natural-language questions.

The application separates **the metadata repository** from **the
connected source data**.

-   The metadata repository stores information MagnifyData learns about
    connected data: schemas, columns, profiles, relationships, glossary
    terms, metrics, facts, and related workspace configuration.
-   Source data remains in the systems to which MagnifyData connects.
    Optional local landing can create a local copy in supported file
    formats.
-   AI services can be configured through a hosted provider using the
    user's own credentials or through a supported local model.

``` mermaid
flowchart TB
    U[User's browser] --> UI[MagnifyData web application]
    UI --> APP[Application and intelligence services]

    SRC[(External data sources<br/>PostgreSQL / MySQL)]
    APP <-->|Read metadata and data| SRC

    APP --> META[(MagnifyData metadata database<br/>PostgreSQL + pgvector)]
    APP --> LAND[(Optional local data files<br/>Parquet / CSV / Iceberg)]

    APP <--> AI[AI provider<br/>Hosted with own key or local model]

    subgraph Local deployment
      UI
      APP
      META
      LAND
      AI
    end
```

The diagram is conceptual. Actual services and optional components
depend on the selected deployment configuration.

## 2. Deployment architecture

The Open Source edition is designed to run locally using Docker Compose.

The standard deployment includes:

1.  **MagnifyData application** --- serves the web interface and runs
    the backend workflows.
2.  **PostgreSQL metadata database** --- stores MagnifyData's workspace
    metadata and application records.
3.  **Persistent storage** --- keeps the metadata database and
    configured local data files between container restarts.
4.  **Optional local AI service** --- can be enabled when setting up a
    local model environment.

The application is exposed on the local machine at:

``` text
http://localhost:5001
```

The Open Source edition is a single-user, single-workspace installation.
It is intended for local access and does not require a sign-in flow.

``` mermaid
flowchart TB
    B[Web browser] -->|localhost:5001| A[MagnifyData application container]
    A --> DB[(PostgreSQL metadata volume)]
    A --> FS[(Local data folder)]
    A -. optional .-> L[Local AI service]
    A --> EXT[External database sources]
    A -. configured provider .-> HOSTED[Hosted AI provider]
```

The Docker Compose deployment keeps the application database separate
from the databases that MagnifyData inspects.

## 3. Main components

### 3.1 Web application

The web application is the user's entry point into MagnifyData. It
provides screens for:

-   Managing workspaces and source connections.
-   Starting discovery and profiling runs.
-   Exploring catalog and relationship information.
-   Reviewing data-quality results.
-   Building business vocabulary, glossary terms, metrics, and facts.
-   Generating documentation.
-   Asking questions through Ask MagnifyData.
-   Exploring connected data through the SQL Explorer when enabled.

The web application communicates with backend services within the
application deployment.

### 3.2 Backend and intelligence services

The backend coordinates connections, discovery, analysis, metadata
storage, and AI-assisted workflows.

Its main responsibilities include:

  -----------------------------------------------------------------------
  Capability                          Responsibility
  ----------------------------------- -----------------------------------
  Connection management               Stores connection configuration and
                                      tests access to source systems

  Discovery                           Reads source schemas, tables,
                                      columns, and available relationship
                                      information

  Profiling                           Calculates statistics about
                                      connected data

  Relationship discovery              Identifies relationships from
                                      database constraints and supported
                                      inference

  Data quality                        Suggests and evaluates data-quality
                                      checks

  Semantic understanding              Helps describe the business meaning
                                      of data assets

  Business vocabulary                 Organizes business terms and links
                                      them to data assets

  Metrics and facts                   Stores defined measures and
                                      evidence-backed facts

  Context and retrieval               Organizes workspace knowledge for
                                      search and question answering

  Documentation                       Produces documents from available
                                      catalog and workspace evidence
  -----------------------------------------------------------------------

Some workflows include human review steps. AI-generated suggestions
should be checked before they are treated as approved business
definitions.

### 3.3 Metadata database

MagnifyData uses PostgreSQL as its internal metadata repository. The
deployment includes pgvector for vector-based search capabilities.

The metadata repository stores information such as:

-   Workspace and connection configuration.
-   Discovered schemas, tables, and columns.
-   Profiling results.
-   Discovered and reviewed relationships.
-   Semantic descriptions and classifications.
-   Data-quality rules and results.
-   Business glossary terms and links to data assets.
-   Metrics, facts, and supporting evidence.
-   Search and application records.

**The metadata database is not a copy of the connected source
databases.** It stores information about those sources and the results
of MagnifyData's analysis.

### 3.4 Source connectors

Source connectors allow MagnifyData to inspect external databases.

The current Open Source documentation identifies PostgreSQL and MySQL as
the database connections verified against real servers. Connector
availability can vary by release; check the release's `FEATURES.md`
before relying on another connector.

MagnifyData uses source connections to discover metadata and, for
supported workflows, read source data for profiling or query execution.

### 3.5 Local data storage

The Open Source edition supports local landing of data to files on the
host machine. Supported formats include:

-   Parquet
-   CSV
-   Iceberg

The local data folder is persisted separately from the metadata
database. This allows landed files to remain available when the
application container is restarted or rebuilt.

The Open Source edition does not provide database-to-database target
landing or the full edition's transformation and data-layer
capabilities.

### 3.6 AI providers

MagnifyData can use:

-   A hosted AI provider configured with the user's own API credentials.
-   A supported local model running in the user's environment.

AI can assist with business understanding, vocabulary and glossary
suggestions, documentation, semantic search, and natural-language
questions.

AI is an optional integration, but AI-powered capabilities require a
suitable provider and model configuration. Exact supported providers and
models are release-dependent.

## 4. Data flow

A typical workflow moves through the following stages.

``` mermaid
flowchart TD
    A[Configure a source connection] --> B[Test the connection]
    B --> C[Discover schemas and tables]
    C --> D[Store discovered metadata]
    D --> E[Profile source data]
    E --> F[Discover relationships]
    F --> G[Evaluate data quality]
    G --> H[Review and enrich business meaning]
    H --> I[Build glossary, metrics and facts]
    I --> J[Prepare searchable context]
    J --> K[Ask questions or generate documents]
```

### Stage 1: Connect

A user creates a connection and provides the required connection
details. MagnifyData tests whether it can reach the source.

### Stage 2: Discover

MagnifyData reads available structural metadata, such as schemas,
tables, columns, data types, and key or relationship information.

### Stage 3: Profile and assess

MagnifyData calculates profile statistics and evaluates configured
data-quality checks. Results are stored in the metadata repository.

### Stage 4: Understand

The system can suggest semantic descriptions and business terms. Users
review and refine these suggestions, then build glossary terms, metrics,
and facts from the available evidence.

### Stage 5: Prepare context

Relevant metadata and approved business knowledge are organized for
search and question-answering workflows. Embeddings support semantic
retrieval when an embedding provider is configured.

### Stage 6: Ask and document

Users can ask questions through Ask MagnifyData or generate documents
from the information available in the workspace. Answers and generated
content should be checked against the evidence shown by the application.

## 5. How data is handled

Understanding where information is stored is important when deploying
MagnifyData.

  -----------------------------------------------------------------------
  Information                         Where it is stored or processed
  ----------------------------------- -----------------------------------
  Source records                      Remain in the connected source
                                      database unless a local landing
                                      workflow is used

  Connection configuration            MagnifyData metadata repository and
                                      deployment configuration

  Discovered schema and catalog       MagnifyData metadata repository

  Profiling and data-quality results  MagnifyData metadata repository

  Glossary, metrics, facts, and       MagnifyData metadata repository
  reviewed context                    

  Optional landed data                Local persistent data folder in
                                      supported formats

  AI requests                         Sent to the configured hosted
                                      provider, or processed by the
                                      configured local model
  -----------------------------------------------------------------------

When using a hosted AI provider, information included in a request is
sent to that provider. Review provider terms and your own data-handling
requirements before enabling AI for sensitive information.

## 6. Security and deployment boundaries

The Open Source edition is intended for a local, single-user deployment.

Important boundaries:

-   The application is intended to be accessed through localhost.
-   The edition has one workspace and no multi-user role-management
    model.
-   Source database credentials should be limited to the access required
    for the intended operations.
-   Keep `.env.open` private. It contains deployment configuration and
    secrets.
-   Do not expose the application or database ports publicly without
    designing and implementing an appropriate security boundary.
-   Hosted AI providers process the information sent to them according
    to their own terms.
-   The SQL Explorer is designed for read-only querying. Review the
    release documentation for its exact query restrictions and supported
    sources.

The Open Source edition does not include the full edition's advanced
security and governance enforcement capabilities. Do not assume that
features such as column masking, deletion workflows, quarantine, or
multi-user access policies are available.

See `SECURITY.md` for security reporting and deployment guidance.

## 7. Open Source edition scope

The architecture is intentionally scoped to a single-user, self-hosted
experience.

The Open Source edition includes the core data intelligence workflow,
including discovery, catalog, profiling, relationships, data quality,
business understanding, glossary, metrics, facts, documents, Ask
MagnifyData, and local data landing.

The following full-edition capabilities are outside the Open Source
edition's scope:

-   Multi-user administration, roles, and multi-workspace tenancy.
-   Single sign-on.
-   Database-to-database target ingestion.
-   Full transformation and data-layer workflows.
-   Scheduling and alerting.
-   Remote and cloud file sources.
-   Merging and master-data-management workflows.
-   Advanced security workflows such as masking, deletion, and
    quarantine.
-   Reference packs.

Feature availability can change between releases. The shipped
`FEATURES.md` is the source of truth for the capabilities and
limitations of a specific release.

## 8. Extending MagnifyData

Contributors should preserve the separation between:

1.  **Source data** --- data owned and managed by the connected systems.
2.  **Metadata and evidence** --- information MagnifyData discovers or
    derives about source data.
3.  **Business context** --- reviewed descriptions, vocabulary, metrics,
    and facts.
4.  **AI-assisted workflows** --- features that use configured models to
    help interpret or retrieve information.

When adding a capability:

-   Keep source-system access explicit and scoped to the operation.
-   Store derived metadata in the metadata repository rather than
    treating it as source data.
-   Make the origin of generated or suggested information clear.
-   Keep human review available for business-critical suggestions.
-   Document whether a feature requires an AI provider.
-   Update `FEATURES.md` when release capabilities or limitations
    change.
-   Include tests for the supported Open Source deployment.

## 9. Related documentation

-   `README.md` --- product overview and quick installation.
-   `GETTING_STARTED.md` --- first-time setup and first workflow.
-   `FEATURES.md` --- features and edition limitations.
-   `CONFIGURATION.md` --- environment and application settings.
-   `CONNECTORS.md` --- supported source connections.
-   `DEPLOYMENT.md` --- deployment and operations.
-   `SECURITY.md` --- security considerations and vulnerability
    reporting.
-   `CONTRIBUTING.md` --- contribution guidelines.

------------------------------------------------------------------------

**Architecture principle:** MagnifyData builds a layer of metadata and
reviewed business context around existing data systems. It is not
intended to replace the databases that own the data.
