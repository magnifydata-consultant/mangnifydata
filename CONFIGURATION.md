# Configuration

This guide explains the main configuration options in the MagnifyData
Open Source edition. Most settings are managed in the application. A
small number of deployment options are configured in `.env.open`.

> **Important:** The setup script creates `.env.open` and generates the
> credentials used by the installation. Keep this file private and
> backed up. Do not commit it to source control or share it in support
> requests.

## 1. Configuration areas

  -----------------------------------------------------------------------
  Area                    Where to configure it   What it controls
  ----------------------- ----------------------- -----------------------
  Installation and        `.env.open` and Docker  Application port,
  runtime                 Compose                 generated secrets,
                                                  services and optional
                                                  local AI service

  Workspace               Workspace page          Workspace name, time
                                                  zone and local landing
                                                  preferences

  Data connections        Connect & run →         Source database or file
                          Connections             connection details

  AI providers            Settings → AI           Embedding provider,
                          Configuration           consultant model and
                                                  Ask MagnifyData model

  SQL Explorer            `.env.open`             Whether Explorer is
                                                  enabled and whether it
                                                  reads live sources or
                                                  landed files

  Local AI                Setup script and AI     Optional Ollama service
                          Configuration           and locally installed
                                                  models
  -----------------------------------------------------------------------

## 2. The `.env.open` file

Run the provided setup script to create the environment file:

**Windows PowerShell**

``` powershell
.\open_setup.ps1
```

**Linux or macOS**

``` bash
./open_setup.sh
```

To include the optional local AI service during setup:

``` powershell
.\open_setup.ps1 -LocalAI
```

``` bash
./open_setup.sh --local-ai
```

The setup process creates `.env.open` with generated database and
application credentials, builds and starts the application and its
database, and prepares the database schema.

### Handling the file safely

-   Keep `.env.open` in the installation folder.
-   Back it up securely. Saved connection passwords depend on the
    generated credential key; losing the file can make those saved
    passwords unreadable.
-   Do not upload it to GitHub or include it in diagnostic logs.
-   Do not replace it with a newly generated file when updating an
    existing installation.
-   Use the same file for every Docker Compose command.

The shipped setup script is the source of truth for the environment
variables and generated values. Avoid adding undocumented variables or
changing generated secrets unless you understand the consequences.

## 3. Application port

The Open Source edition listens on `http://localhost:5001` by default.
It binds to the local machine rather than exposing the application on
the network.

The deployment supports a custom host port through
`MAGNIFYDATA_OPEN_PORT` in `.env.open`. If you change it, use the new
port when opening the application in your browser.

The full MagnifyData application uses a separate port and Docker
project; the Open Source deployment has its own database and persistent
volumes.

## 4. Workspace settings

On the first visit, create a workspace and choose:

-   **Workspace name** --- a label for this MagnifyData workspace.
-   **Time zone** --- used for displaying workspace-related dates and
    times.
-   **Landing preferences** --- choose the available local file format
    and retention preferences.

In the Open Source edition, landing writes files to the installation's
`byod_data` folder. Supported local formats are Parquet, CSV and
Iceberg. The folder is mounted separately from the application container
so landed data remains on the host machine when containers are rebuilt.

Back up `byod_data` separately from `.env.open`.

## 5. Data connection settings

Create source connections from **Connect & run → Connections**.

For a database connection, provide the fields requested by the
connection type, such as:

-   Host
-   Port
-   Database
-   Schema, where applicable
-   User name
-   Password

Save the connection and use **Test** before running discovery or
profiling.

### Connecting to a database on the host computer

When MagnifyData runs inside Docker, `localhost` refers to the
application container, not the host computer. For a database running
directly on the same computer, use:

``` text
host.docker.internal
```

The database must also accept connections from Docker, and the relevant
port must be allowed by the host firewall. Follow your database
administrator's security requirements when changing listener or
client-access settings; do not broadly expose a database to untrusted
networks.

The connection screen indicates whether a connector is ready, in
preview, or not yet available. Treat that status as authoritative and
test the connection against your own server before relying on it.

## 6. AI configuration

Open **Settings → AI Configuration** to configure the models used for
search embeddings, the Magnify Data Consultant and Ask MagnifyData.

You can use a hosted provider with your own API key, or configure local
models when the optional local AI service is installed.

### Hosted OpenAI configuration

The implementation guide documents this example configuration:

**Search / embedding provider**

-   Provider: `openai`
-   Model: `text-embedding-3-small`
-   Dimensions: `1536`
-   API key: your OpenAI API key
-   Save the configuration and check that the active embedding provider
    is displayed.

**Consultant model**

-   Provider: OpenAI
-   Model: choose a model available to your API account
-   Reasoning effort: choose an appropriate level; higher effort can
    take longer and cost more
-   API key: may be left empty when the application is configured to
    reuse the search provider key
-   Use **Test and save**.

**Ask MagnifyData model**

-   Provider: OpenAI
-   Model: choose a model available to your API account
-   API key: may be left empty when reusing the configured search
    provider key
-   Use **Test and save**.

Model availability depends on the provider account and its permissions.
Use the configuration page's test feedback to confirm that the selected
model can be called.

The application guide also describes DeepSeek as a hosted-provider
option. Follow the provider choices and validation shown in your
installed version rather than assuming that every model name is
interchangeable.

### Consultant mode

The implementation guide recommends setting **Magnify Data Consultant
Mode** to `METADATA_ONLY` for the documented setup. Save the setting
after selecting the mode.

### Local models with Ollama

Local AI is optional. It requires the local AI service to have been
included during setup, or started separately with the local-ai Compose
profile:

``` bash
docker compose --env-file .env.open --profile local-ai up -d
```

In **Settings → AI Configuration**:

1.  Review the local model recommendations and their fit indicators.
2.  Install a model marked as suitable for the machine.
3.  Select **Use** for the relevant AI job.
4.  Configure Consultant Mode as required.

To list models installed in the local Ollama service:

``` bash
docker compose --env-file .env.open --profile local-ai exec ollama ollama list
```

Local inference performance depends on available system memory and
compute resources. Larger models may not fit or may respond slowly.

## 7. SQL Explorer

Explorer is enabled by default in the Open Source deployment. It can be
disabled through `.env.open`:

``` dotenv
BYOD_UI_EXPLORER=false
```

After changing the setting, recreate or update the running services:

``` bash
docker compose --env-file .env.open up -d
```

### Select what Explorer reads

The Open Source edition reads live PostgreSQL and MySQL source databases
by default. To have Explorer query the locally landed files instead,
set:

``` dotenv
BYOD_EXPLORER_MODE=landed
```

Then apply the updated Compose configuration:

``` bash
docker compose --env-file .env.open up -d
```

The landed-file mode reads the local CSV, Parquet or Iceberg data in
`byod_data`. The source mode queries the connected PostgreSQL or MySQL
source.

Explorer is read-only. It accepts a single-table `SELECT` query; it does
not provide general-purpose write access to source systems.

## 8. Starting, stopping and inspecting the deployment

Run these commands from the Open Source installation folder:

``` bash
# Check service status
docker compose --env-file .env.open ps

# View recent application logs
docker compose --env-file .env.open logs app --tail 80

# Stop the services (persistent data is retained)
docker compose --env-file .env.open down

# Start the services again
docker compose --env-file .env.open up -d
```

Always include `--env-file .env.open`. Omitting it can cause Compose to
run without the configuration generated for this installation.

## 9. Updating an installation

When installing a new release:

1.  Back up `.env.open` and the `byod_data` folder.
2.  Copy the new release files into the installation folder.
3.  Keep the existing `.env.open`; do not regenerate it.
4.  Rebuild and start the services, then apply the schema update:

``` bash
docker compose --env-file .env.open up -d --build
docker compose --env-file .env.open exec app python apply_schema.py
```

Follow any release-specific upgrade notes shipped with the version.

## 10. Backup checklist

Keep these installation assets safe:

  -----------------------------------------------------------------------
  Item                                Why it matters
  ----------------------------------- -----------------------------------
  `.env.open`                         Contains generated credentials and
                                      keys needed to access saved
                                      connection credentials

  `byod_data/`                        Contains locally landed data files

  PostgreSQL data volume              Contains the application's
                                      metadata, workspace configuration
                                      and stored results
  -----------------------------------------------------------------------

A backup is only useful if it can be restored. Periodically verify your
backup process and keep backup copies access-controlled.

## 11. Troubleshooting configuration

**The application does not start**

Check Docker service status and inspect the application logs:

``` bash
docker compose --env-file .env.open ps
docker compose --env-file .env.open logs app --tail 80
```

**A database connection test fails**

Check the host name, port, database name, credentials, server listener
configuration and firewall rules. For a database on the host computer,
check whether `host.docker.internal` is the correct host value from the
container.

**A hosted AI model test fails**

Check the API key, provider selection, model name and account access.
Use the error returned by **Test and save** to identify the issue.

**A local model is unavailable**

Check that the local-ai profile is running and that the model has
finished downloading:

``` bash
docker compose --env-file .env.open --profile local-ai ps
docker compose --env-file .env.open --profile local-ai exec ollama ollama list
```

**Explorer shows no landed tables**

Confirm that landing has completed, that `byod_data` exists and contains
the landed files, and that `BYOD_EXPLORER_MODE=landed` is set if you
intend to query the landed copy.
