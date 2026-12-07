# Deployment

This guide explains how to deploy the MagnifyData Open Source edition
with Docker Compose on a local computer.

The supplied setup scripts create a separate application deployment with
its own PostgreSQL database. The default web address is
`http://localhost:5001`.

## 1. Deployment overview

The Open Source deployment includes:

-   The MagnifyData web application.
-   A dedicated PostgreSQL database for workspace metadata and
    application state.
-   Persistent storage managed by Docker for the database.
-   A host folder named `byod_data` for locally landed data files.
-   An optional Ollama service for local AI models.

The application port is bound to the local machine. The Open Source
edition is a single-workspace, single-local-user deployment and does not
provide sign-in in its standard configuration. Do not treat it as a
network-facing multi-user service.

The deployment uses its own Docker Compose project and database volume,
separate from the full MagnifyData application.

## 2. Prerequisites

Before starting, install:

-   Docker Desktop on Windows, or Docker Engine with the Docker Compose
    plugin on Linux.
-   A terminal: PowerShell on Windows, or a shell on Linux/macOS.
-   The MagnifyData Open Source release archive.

For local AI models, allow additional memory and disk space. The
implementation guide recommends allocating 8 GB or more of memory to
Docker if you plan to run a local model. Actual requirements depend on
the model selected.

## 3. Prepare the installation folder

1.  Download the Open Source release archive.
2.  Extract it into its own folder. For example:

``` powershell
E:\magnifydata-opensource
```

3.  Open a terminal in that folder.

Keep the Open Source edition in a separate folder from any full
MagnifyData installation.

## 4. Run the setup script

Run the setup script once for a new installation.

**Windows PowerShell**

``` powershell
.\open_setup.ps1
```

**Linux or macOS**

``` bash
chmod +x ./open_setup.sh
./open_setup.sh
```

The script:

1.  Creates `.env.open` with generated database and application secrets.
2.  Builds and starts the application and its PostgreSQL database.
3.  Applies the database schema.
4.  Prints the application address.

Keep `.env.open` private and back it up securely. It contains generated
credentials and keys needed by the installation. Do not delete or
regenerate it when updating an existing deployment.

### Optional: include local AI

To include the Ollama service during setup:

**Windows PowerShell**

``` powershell
.\open_setup.ps1 -LocalAI
```

**Linux or macOS**

``` bash
./open_setup.sh --local-ai
```

Local AI is optional. You can instead configure a hosted AI provider
using your own key in the application.

## 5. Verify the deployment

From the installation folder, run:

``` bash
docker compose --env-file .env.open ps
```

Confirm that the application and database services are running and that
the database reports healthy.

Open:

``` text
http://localhost:5001
```

On first launch, create the workspace and select its time zone.

## 6. Everyday operations

Run all Compose commands from the installation folder and include the
environment file.

``` bash
# View service status
docker compose --env-file .env.open ps

# View recent application logs
docker compose --env-file .env.open logs app --tail 80

# Stop the deployment (persistent data is retained)
docker compose --env-file .env.open down

# Start the deployment
docker compose --env-file .env.open up -d
```

Do not use `docker compose down -v` as a routine stop command. Removing
volumes can delete persistent application database data.

### After restarting the computer

1.  Start Docker Desktop or the Docker service.
2.  Wait until Docker is ready.
3.  If the application has not started, run:

``` bash
docker compose --env-file .env.open up -d
docker compose --env-file .env.open ps
```

## 7. Persistent data

The deployment stores different kinds of information in different
places:

  -----------------------------------------------------------------------
  Data                                Storage
  ----------------------------------- -----------------------------------
  Workspace metadata, settings and    Dedicated PostgreSQL Docker volume
  application state                   

  Generated secrets and connection    `.env.open`
  credential key                      

  Locally landed CSV, Parquet and     `byod_data/` on the host machine
  Iceberg files                       

  Optional local model data           Docker-managed model storage when
                                      the local AI service is enabled
  -----------------------------------------------------------------------

The `byod_data` folder is mounted from the host into the application
container so landed files remain available after a container rebuild.

Back up `.env.open`, the PostgreSQL data volume and `byod_data`. These
are separate assets; copying only the application folder is not a
complete backup of the installation.

The release setup and update instructions do not define a complete
database-volume restore procedure. Use a tested PostgreSQL backup and
restore process appropriate to your Docker environment before relying on
disaster recovery.

## 8. Update an existing installation

When installing a newer release:

1.  Stop or otherwise safely prepare the existing deployment for the
    update.
2.  Back up `.env.open`, the PostgreSQL database and `byod_data`.
3.  Extract the new release files into the existing installation folder.
4.  Keep the existing `.env.open`.
5.  Review and apply any release-specific instructions, including any
    `DELETED_FILES.txt` supplied with the release.
6.  Rebuild and start the services.
7.  Apply the schema update.

``` bash
docker compose --env-file .env.open up -d --build
docker compose --env-file .env.open exec app python apply_schema.py
```

Open the application and verify that the workspace, connections and
expected pages are available.

## 9. Optional local AI service

If local AI was not included during initial setup, start the optional
service with the Compose profile:

``` bash
docker compose --env-file .env.open --profile local-ai up -d
```

Check its status:

``` bash
docker compose --env-file .env.open --profile local-ai ps
```

List locally installed models:

``` bash
docker compose --env-file .env.open --profile local-ai exec ollama ollama list
```

Install and select models through **Settings → AI Configuration**.
Choose models that fit the memory and compute resources available to
Docker.

## 10. Troubleshooting

### Docker is not running

Start Docker Desktop or the Docker service, then check:

``` bash
docker compose --env-file .env.open ps
```

### The application does not open

Check the service status and application logs:

``` bash
docker compose --env-file .env.open ps
docker compose --env-file .env.open logs app --tail 80
```

Confirm that you are using the configured port. The default is `5001`.

### The database is not healthy

Inspect the service status and logs:

``` bash
docker compose --env-file .env.open ps
docker compose --env-file .env.open logs --tail 100
```

Do not delete the database volume as a troubleshooting shortcut; it may
contain the only copy of your workspace data.

### Landed files are missing

Confirm that the `byod_data` folder exists in the installation directory
and that the landing run completed. Back up this folder independently.

### Local AI is unavailable

Check that the local-ai profile is running and inspect the model list:

``` bash
docker compose --env-file .env.open --profile local-ai ps
docker compose --env-file .env.open --profile local-ai exec ollama ollama list
```

## 11. Deployment checklist

Before considering a deployment ready:

-   [ ] Docker is installed and running.
-   [ ] The release archive has been extracted into its own folder.
-   [ ] The setup script completed successfully.
-   [ ] `.env.open` is stored securely and backed up.
-   [ ] Application and database services are running.
-   [ ] The database reports healthy.
-   [ ] The application opens at the configured local address.
-   [ ] The first workspace has been created.
-   [ ] Required source connections have been tested.
-   [ ] `byod_data` is preserved and included in backups if local
    landing is used.
-   [ ] The deployment is not exposed as a multi-user network service.
