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

MagnifyData helps you move beyond tables and columns to understand the structure, quality, relationships, and business meaning of your data.

Connect supported data sources, discover what is inside them, profile their contents, explore relationships, build business context, and ask questions with AI-assisted insights — all from a local workspace.

<table>
  <tr>
    <td width="50%">
      <h3>🔎 Discover</h3>
      Explore schemas, tables, columns, and metadata from connected sources.
    </td>
    <td width="50%">
      <h3>📊 Profile</h3>
      Inspect row counts, nulls, distinct values, and profiling results.
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h3>🔗 Understand relationships</h3>
      Discover relationships between tables and review supporting evidence.
    </td>
    <td width="50%">
      <h3>🧭 Build business context</h3>
      Develop vocabulary, glossary terms, metrics, facts, and descriptions with human review.
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h3>✨ Ask questions</h3>
      Ask natural-language questions and inspect answers with supporting evidence.
    </td>
    <td width="50%">
      <h3>⌨️ Explore with SQL</h3>
      Use the read-only Data Explorer to inspect supported connected sources.
    </td>
  </tr>
</table>

## Quick start

MagnifyData runs locally using Docker Compose.

### 1. Prerequisites

- Docker Desktop, or Docker Engine with the Docker Compose plugin
- MagnifyData Open Source release package
- Network access from the application to the data source you want to connect

### 2. Install

<details open>
<summary><strong>Windows (PowerShell)</strong></summary>

Extract the release package, open PowerShell in the extracted folder, and run:

```powershell
.\open_setup.ps1
```

</details>

<details>
<summary><strong>Linux / macOS</strong></summary>

Extract the release package, open a terminal in the extracted folder, and run:

```bash
./open_setup.sh
```

</details>

### 3. Open MagnifyData

When setup completes, open:

<div align="center">

### <a href="http://localhost:5001">http://localhost:5001</a>

</div>

Check the services at any time:

```bash
docker compose --env-file .env.open ps
```

For the full walkthrough, see **[Getting Started](GETTING_STARTED.md)**.

## AI options

AI-assisted capabilities can be configured using a supported hosted provider with your own API key, or an optional local model service where supported.

Discovery and profiling can be run without configuring an AI provider. Review the AI configuration and governance settings before allowing AI workflows to use real data values.

## Designed for local use

The standard Open Source setup is a **single-user local installation with no sign-in**. The application is bound to localhost and is intended for use on the computer where it is installed.

> [!IMPORTANT]
> Do not expose the default deployment to the public internet or a shared network. It is not designed as a multi-user or internet-facing deployment. Review [SECURITY.md](SECURITY.md) before connecting sensitive or business-critical data.

## Documentation

<table>
  <thead>
    <tr>
      <th>Guide</th>
      <th>What you'll find</th>
    </tr>
  </thead>
  <tbody>
    <tr><td><a href="GETTING_STARTED.md">Getting Started</a></td><td>Installation, first run, and troubleshooting</td></tr>
    <tr><td><a href="FEATURES.md">Features</a></td><td>Feature overview and edition scope</td></tr>
    <tr><td><a href="ARCHITECTURE.md">Architecture</a></td><td>How the platform is structured</td></tr>
    <tr><td><a href="CONFIGURATION.md">Configuration</a></td><td>Application and AI configuration</td></tr>
    <tr><td><a href="CONNECTORS.md">Connectors</a></td><td>Supported data connections and setup</td></tr>
    <tr><td><a href="DEPLOYMENT.md">Deployment</a></td><td>Deployment, updates, and operations</td></tr>
    <tr><td><a href="SECURITY.md">Security</a></td><td>Security model and safe operation</td></tr>
    <tr><td><a href="CONTRIBUTING.md">Contributing</a></td><td>How to contribute to the project</td></tr>
    <tr><td><a href="ROADMAP.md">Roadmap</a></td><td>Potential future directions</td></tr>
  </tbody>
</table>

## Contributing

Contributions, ideas, bug reports, and documentation improvements are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

MagnifyData Open Source is distributed under the **Apache License 2.0**. See the [LICENSE](LICENSE) file for the full terms.

The license does not grant rights to use the MagnifyData name or trademarks except as permitted by applicable law and the license terms.

---

<div align="center">

**MagnifyData**

*Understand your data. Discover its meaning. Get answers backed by evidence.*

</div>
