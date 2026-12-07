# Getting Started with MagnifyData

This guide takes you from installation to exploring a connected data
source and asking your first question.

MagnifyData Open Source runs locally using Docker Compose. The
application is available at `http://localhost:5001`.

## 1. What you need

Before you begin, make sure you have:

-   A computer running Windows, macOS, or Linux.
-   Docker installed and running. On Windows, use Docker Desktop.
-   The MagnifyData Open Source release files.
-   Access credentials for the database or data source you want to
    explore.
-   An AI provider key, or a computer capable of running a supported
    local model, if you want to use AI-powered features.

Allow Docker sufficient memory for the application and its database.
More memory may be needed when running local AI models.

## 2. Install and start MagnifyData

Extract the release archive into a dedicated folder. Open a terminal in
that folder.

### Windows

Run the setup script:

``` powershell
.\open_setup.ps1
```

To include the optional local AI service:

``` powershell
.\open_setup.ps1 -LocalAI
```

If PowerShell blocks the setup script, you may need to allow locally
created scripts for your user:

``` powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Then run the setup script again.

### macOS and Linux

Run:

``` bash
chmod +x open_setup.sh
./open_setup.sh
```

To include the optional local AI service:

``` bash
./open_setup.sh --local-ai
```

The setup process creates the `.env.open` configuration file, builds and
starts the application and its database, and prepares the database.

**Important:** Keep `.env.open` safe and include it in your backups. It
contains configuration and secrets used by your installation. Do not
commit it to Git or share it publicly.

## 3. Confirm that the services are running

From the MagnifyData folder, run:

``` bash
docker compose --env-file .env.open ps
```

Check that the application and database services are running and that
the database reports a healthy status.

Open MagnifyData in your browser:

`http://localhost:5001`

The Open Source edition is designed for a local, single-user
installation. It does not require a sign-in.

## 4. Create your workspace

On the first visit:

1.  Create your workspace.
2.  Enter a workspace name.
3.  Select your time zone.
4.  Continue to the Home page.

The Open Source edition supports one workspace in a local installation.

## 5. Configure AI (optional, for AI-powered features)

AI configuration is used for capabilities such as business
understanding, glossary assistance, documentation, and Ask MagnifyData.

Open **Settings → AI Configuration** and configure the providers and
models available in your installation.

You can use either:

-   **A hosted provider:** enter your own supported provider credentials
    and select an available model.
-   **A local model:** if you enabled the local AI service during setup,
    select and install a model supported by your machine.

Configure the embedding provider as well if you want to use semantic
search. Select a supported embedding model and enter the required
provider credentials.

Use the configuration page's test or save controls to verify your
settings. Check **Settings → Cost** if available in your build to review
hosted AI usage.

**Data and privacy:** When you use a hosted AI provider, information
sent for an AI task is processed by that provider under its terms.
Review what data is sent and the provider's privacy terms before
connecting production or sensitive data. A local model can keep model
processing on your machine, but you should still review your overall
deployment and data-source security.

## 6. Connect a data source

Open **Connect & run → Connections**.

1.  Select **New connection**.
2.  Choose a supported source type.
3.  Enter the connection details, such as host, port, database, schema,
    username, and password.
4.  Save the connection.
5.  Run the connection test and confirm that it succeeds.

### Connecting to a database on the same computer

Because MagnifyData runs inside Docker, `localhost` inside the
application container refers to that container, not your host computer.

For a database running on the same computer, use:

``` text
host.docker.internal
```

Use the database's actual port and credentials.

If the connection test fails, check that:

-   The database service is running.
-   The host and port are correct.
-   The database accepts connections from Docker.
-   The relevant firewall rules allow the connection.
-   The database user has the required read access.

Avoid opening your database broadly to the public internet. Configure
network access narrowly for your local environment.

## 7. Run your first discovery

After the connection test succeeds:

1.  Open **Connect & run → Manual Run**.
2.  Select the connection you want to inspect.
3.  Enable relationship discovery, profiling, and data quality checks.
4.  Start the run and wait for it to finish.

MagnifyData will inspect the source metadata, identify tables and
columns, discover relationships, profile the data, and evaluate
data-quality checks.

The discovery and profiling workflow does not require AI.

## 8. Explore the results

After the run, review the available discovery areas:

-   **Data Catalog:** browse discovered tables and columns.
-   **Profiling:** review profile information such as row counts, empty
    values, and distinct values.
-   **Relationships:** inspect discovered relationships between tables.
-   **Data Quality:** review suggested checks and their results.
-   **Schema Changes:** review changes detected across subsequent runs.

Run discovery again when you want to refresh the metadata and profiling
results.

## 9. Build business understanding

To generate business context from your data, open **Connect & run → Run
Implementation** and select **Start / Resume**.

The process runs through stages and pauses at review points. Depending
on the stage, you may be asked to:

-   Review governance and data sensitivity information.
-   Answer questions about your business and data.
-   Review and approve suggested business vocabulary.
-   Review proposed glossary terms, metrics, facts, or descriptions.

Complete each review and select **Start / Resume** to continue. You can
return later and resume a paused run.

After the process completes, explore the available sections under
**Understand**, including Business Understanding, Semantics, Business
Vocabulary, Business Glossary, Metrics, Facts, and generated Documents.

Review AI-generated suggestions before accepting or using them. They
should be checked against your organization's definitions and source
data.

## 10. Ask a question

Open **Ask → Ask MagnifyData**.

Enter a question in everyday language. For example:

> How many orders were placed each month?

MagnifyData can return an answer together with the query and supporting
evidence available for that question.

If a question cannot be answered, review **Unanswered Questions**. The
missing information may need to be added to your business vocabulary,
glossary, metrics, or facts before asking again.

## 11. Optional: Explore data with SQL

If the Explorer is enabled in your installation, open **Discover →
Explorer**.

Select a connection and run SQL to inspect its data. The Open Source
Explorer is intended for read-only queries; it should not be used to
modify source data.

## 12. Everyday commands

Run these commands from the MagnifyData installation folder:

``` bash
# Check service status
docker compose --env-file .env.open ps

# View recent application logs
docker compose --env-file .env.open logs app --tail 80

# Stop the services
docker compose --env-file .env.open down

# Start the services again
docker compose --env-file .env.open up -d
```

Stopping the services does not remove the persistent database volume.

After restarting your computer, make sure Docker is running. If
MagnifyData has not started automatically, run the start command above.

## 13. Troubleshooting

If something does not work:

1.  Note the page and action that caused the problem.
2.  Check whether the application and database services are running.
3.  Review the application logs:

``` bash
docker compose --env-file .env.open logs app --tail 80
```

4.  Check the connection settings if the issue relates to a source
    database.
5.  Keep `.env.open` intact when restarting or troubleshooting.

When asking for support, include the relevant error message and
application logs. Remove passwords, API keys, tokens, and other secrets
before sharing logs.

------------------------------------------------------------------------

## Your first-session checklist

-   [ ] Docker is installed and running.
-   [ ] MagnifyData setup completed.
-   [ ] Application is available at `http://localhost:5001`.
-   [ ] Workspace created.
-   [ ] AI provider configured, if needed.
-   [ ] Data source connection test passed.
-   [ ] First discovery run completed.
-   [ ] Catalog, profiling, relationships, and data quality reviewed.
-   [ ] Business understanding reviewed, if AI features are configured.
-   [ ] First question submitted to Ask MagnifyData.

For feature availability and edition scope, see
[FEATURES.md](FEATURES.md). For configuration details, see
[CONFIGURATION.md](CONFIGURATION.md).
