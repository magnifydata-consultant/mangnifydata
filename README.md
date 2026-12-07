<div align="center">

# MagnifyData

### Understand your data. Discover its meaning. Get answers backed by evidence.

**Open-source data intelligence for discovery, profiling, business context, and evidence-backed answers.**

<br>

[Getting Started](GETTING_STARTED.md) · [Features](FEATURES.md) · [Architecture](ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

<br>

</div>

---

## Make your data easier to understand

MagnifyData is an open-source data intelligence platform that helps you understand, explore, and document your data.

Connect your databases, discover their structure, profile data, identify relationships, build a business glossary, and generate evidence-backed facts. Then ask questions in natural language and get answers grounded in your data.

MagnifyData brings data discovery, profiling, business understanding, and AI-assisted analysis together in one self-hosted application.

## Why MagnifyData?

Understanding an unfamiliar database takes time. Data engineers, analysts, and solution architects often need to manually investigate schemas, understand relationships, profile tables, document business definitions, and prepare technical documentation.

MagnifyData automates much of this work. It turns existing databases into an organized source of data intelligence, helping you move from raw database structures to meaningful, documented, and searchable information.

## Key features

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🔎 1. Data Discovery &amp; Catalog</h3>
      <ul>
        <li>Automatically discover database tables and columns.</li>
        <li>Identify data types, primary keys, and foreign keys.</li>
        <li>Explore database structures through a unified catalog.</li>
        <li>Understand individual tables and their relationships.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>📊 2. Data Profiling</h3>
      <ul>
        <li>Analyze column characteristics and data distributions.</li>
        <li>Identify empty values, distinct values, and statistical patterns.</li>
        <li>Understand duplicate records and changes between profiling runs.</li>
        <li>Generate insights from actual data rather than assumptions.</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>✅ 3. Data Quality</h3>
      <ul>
        <li>Suggest data-quality rules from profiling results.</li>
        <li>Review and approve proposed rules.</li>
        <li>Execute quality checks and identify failures.</li>
        <li>Understand the quality of your data assets.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>🧭 4. Business Understanding</h3>
      <ul>
        <li>Build a business glossary.</li>
        <li>Associate business definitions with database columns.</li>
        <li>Identify semantic meaning and sensitivity classifications.</li>
        <li>Discover relationships between business concepts and technical assets.</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>📈 5. Facts &amp; Metrics</h3>
      <ul>
        <li>Build evidence-backed facts from discovered data.</li>
        <li>Define and manage business metrics.</li>
        <li>Review analytical facts before using them.</li>
        <li>Maintain traceability between answers and underlying evidence.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>✨ 6. Ask MagnifyData</h3>
      <ul>
        <li>Ask questions about your data using natural language.</li>
        <li>Retrieve answers from verified facts and confirmed metrics.</li>
        <li>Generate answers using governed data context.</li>
        <li>Use controlled SQL execution when enabled.</li>
      </ul>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>⌨️ 7. Data Explorer</h3>
      <ul>
        <li>Explore PostgreSQL and MySQL databases using an SQL editor.</li>
        <li>Browse database objects and inspect table structures.</li>
        <li>Execute read-only queries.</li>
        <li>Save queries and access query history.</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>📚 8. Documentation Generation</h3>
      <p>Generate technical and governance documentation using discovered metadata and actual data evidence.</p>
      <p>Examples include data dictionaries, database inventories, metadata coverage reports, data classification registers, and architecture and governance documentation.</p>
    </td>
  </tr>
  <tr>
    <td colspan="2" valign="top">
      <h3>🤖 9. AI Integration</h3>
      <ul>
        <li>Connect your own hosted AI provider.</li>
        <li>Run supported open-source models locally using Ollama.</li>
        <li>Use MagnifyData's non-AI capabilities without configuring an AI provider.</li>
      </ul>
    </td>
  </tr>
</table>

## Supported technologies

| Component | Technology |
|---|---|
| Application | Python / Flask |
| Database | PostgreSQL |
| Database vector support | pgvector |
| Data processing | Python / DuckDB |
| Frontend | HTML, CSS, JavaScript |
| Deployment | Docker Compose |
| Local AI | Ollama |
| Database connections | PostgreSQL, MySQL |

PostgreSQL and MySQL database connections have been verified against real servers. Other database integrations should be considered experimental unless explicitly marked as verified in the feature documentation.

## Quick start

MagnifyData runs locally using Docker Compose.

### Prerequisites

- Docker Desktop (Windows) or Docker Engine (Linux/macOS)
- Docker Compose
- MagnifyData Open Source release package
- Internet connection for the initial image build
- Network access from the application to the data source you want to connect
- Approximately 8 GB of available memory recommended when running local AI models; actual requirements depend on the selected model

### Installation

Extract the release package and run the setup script from its directory.

<details open>
<summary><strong>Windows — PowerShell</strong></summary>

```powershell
.\open_setup.ps1
```

To include the optional local AI service:

```powershell
.\open_setup.ps1 -LocalAI
```

</details>

<details>
<summary><strong>Linux / macOS</strong></summary>

```bash
chmod +x open_setup.sh
./open_setup.sh
```

To include the optional local AI service:

```bash
./open_setup.sh --local-ai
```

</details>

The setup script automatically:

1. Generates local configuration and secure credentials.
2. Creates the environment configuration file.
3. Builds the application Docker image.
4. Starts MagnifyData and its PostgreSQL database.
5. Initializes the database schema.

When installation completes, open:

<div align="center">

### <a href="http://localhost:5001">http://localhost:5001</a>

</div>

For the complete installation walkthrough and troubleshooting, see [GETTING_STARTED.md](GETTING_STARTED.md).

### Configure AI

You can connect your own hosted AI provider through the application, or run supported local models using Ollama when the local AI option is enabled.

AI-assisted capabilities are optional. Discovery and profiling can be used without configuring an AI provider. Review AI configuration and governance settings before allowing AI workflows to use real data values.

### Managing MagnifyData

Run these commands from the installation directory.

```bash
# Check running services
docker compose --env-file .env.open ps

# View application logs
docker compose --env-file .env.open logs app --tail 80

# Stop MagnifyData (keeps persisted data)
docker compose --env-file .env.open down

# Start MagnifyData
docker compose --env-file .env.open up -d
```

**Protect your configuration:** Keep your `.env.open` file safe. It contains credentials and encryption keys required to access your installation and stored connection passwords. Include it in your secure backup process, and never commit it to GitHub.

## How it works

MagnifyData follows a straightforward workflow:

1. **Connect** — Connect your PostgreSQL or MySQL database.
2. **Discover** — Identify tables, columns, and relationships.
3. **Profile** — Understand data characteristics and quality.
4. **Organize** — Build semantic definitions, glossary terms, and classifications.
5. **Generate** — Produce facts, metrics, and documentation.
6. **Ask** — Explore your data through natural-language questions.

The result is a structured understanding of your data that can support technical analysis, business understanding, and AI-assisted exploration.

## Open Source edition

MagnifyData is currently distributed as a single-user, self-hosted application. The Open Source edition includes core data intelligence capabilities while maintaining a deliberately limited deployment model.

### Included

- One local workspace
- Single-user operation without sign-in
- Database discovery and catalog
- Data profiling and quality checks
- Semantic analysis and classification
- Business glossary
- Facts and metrics
- Natural-language data exploration
- Documentation generation
- Local and hosted AI model support
- Local file landing and Data Explorer

### Not included in the current edition

- Multi-user access and role management
- Multiple workspaces and multi-tenancy
- Enterprise single sign-on
- Data masking and advanced access policies
- Data transformations and data layers
- Database-to-database ingestion
- Data lineage
- Automated scheduling and alerts
- Cloud and SaaS data-source integrations
- Pre-built reference packs

See [FEATURES.md](FEATURES.md) for detailed feature scope and release status.

## Security & privacy

MagnifyData is designed to run on your own machine.

- The web application is published on localhost in the standard Open Source setup.
- Database connection passwords are encrypted at rest.
- SQL exploration uses read-only database sessions.
- AI integration can use your own provider credentials or supported local models.

When using a hosted AI provider, information included in prompts is sent to that provider. Review the provider's data-handling policies before enabling AI features. Local model use can avoid sending that inference request to a hosted AI provider, but does not mean that all application network traffic is disabled.

The current Open Source edition is intended for single-user local operation, not direct public internet exposure or shared multi-user use. Do not expose the default deployment to the public internet or a shared network.

See [SECURITY.md](SECURITY.md) for additional information.

## Documentation

| Guide | Description |
|---|---|
| [Getting Started](GETTING_STARTED.md) | Installation, first-time setup, and troubleshooting |
| [Features](FEATURES.md) | Detailed feature documentation and edition scope |
| [Architecture](ARCHITECTURE.md) | Application architecture |
| [Configuration](CONFIGURATION.md) | Application and AI configuration |
| [Connectors](CONNECTORS.md) | Database and integration support |
| [Deployment](DEPLOYMENT.md) | Deployment, updates, and maintenance |
| [Security](SECURITY.md) | Security practices and safe operation |
| [Contributing](CONTRIBUTING.md) | Contribution guidelines |
| [Roadmap](ROADMAP.md) | Planned development |

## Contact

For more information about MagnifyData, visit our website or get in touch with the team.

- **Website:** [https://www.magnifydata.net/](https://www.magnifydata.net/)
- **Email:** [founder@magnifydata.net](mailto:founder@magnifydata.net)

## Contributing

MagnifyData is an open-source project, and contributions are welcome.

You can contribute by:

- Reporting bugs.
- Suggesting new features.
- Improving documentation.
- Submitting code improvements.
- Sharing feedback and use cases.

Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

MagnifyData is released under the Apache License 2.0. See [LICENSE](LICENSE) for the full license terms.

The license does not grant rights to use the MagnifyData name or trademarks except as permitted by applicable law and the license terms.

---

<div align="center">

**MagnifyData**

*Make your data understandable.*

</div>
