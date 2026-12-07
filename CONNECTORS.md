# Connectors

MagnifyData connects to data sources so it can discover their
structures, profile data, identify relationships and run data-quality
checks. The Open Source edition is designed for a single local
workspace.

This guide explains how to add and test connections, what connector
status means, and how local data landing works.

## 1. Connector availability

The connection screen is the authoritative place to check which
connector types are offered by your installed release and what each one
can do.

Each connector is labelled with a plain-language availability status:

  -----------------------------------------------------------------------
  Status                              Meaning
  ----------------------------------- -----------------------------------
  **Ready**                           The connector is available for the
                                      capabilities described on its card.
                                      Test it against your own server
                                      before use.

  **Preview**                         The connector is offered, but has
                                      not yet been confirmed against a
                                      real server of that type. Validate
                                      it carefully before relying on it.

  **Not available yet**               The connector is not available for
                                      use in this edition.
  -----------------------------------------------------------------------

PostgreSQL and MySQL are the confirmed live database sources for the
Open Source edition's Data Explorer. The Explorer opens a read-only
session against these sources and applies a query timeout.

Other database types may appear in the connection interface with a
Preview or Not available yet status. Do not assume that a driver being
present or a connection form being visible means that the connector is
production-ready. In particular, production support for SQL Server and
Oracle is not guaranteed by this release documentation.

## 2. Add a database connection

1.  Open **Connect & run → Connections**.
2.  Select **+ New connection**.
3.  Choose the database type.
4.  Enter the connection details requested by the form.
5.  Save the connection.
6.  Select **Test** and confirm that the test succeeds.

Typical database connection details include:

-   **Host** --- the database server name or address.
-   **Port** --- the database listener port.
-   **Database** --- the database name.
-   **Schema** --- where the form requests it.
-   **User name** and **Password** --- credentials with the access
    required for discovery and profiling.

Use a database account with only the permissions needed for the
operations you intend to perform. Follow your organisation's security
requirements for credentials and network access.

### Connecting to a database on the same computer

The application runs inside Docker. If the database is running directly
on the host computer, `localhost` inside the application container
refers to the container itself.

On supported Docker Desktop installations, use:

``` text
host.docker.internal
```

Also confirm that the database accepts connections from Docker and that
the database port is allowed by the host firewall. Avoid exposing the
database to untrusted networks.

## 3. Test and troubleshoot a connection

Always test a new connection before starting a run.

MagnifyData shows a clear success or failure message for connection
tests. If a test fails, check:

1.  The host name and port.
2.  The database name and schema.
3.  The user name and password.
4.  Whether the database service is running.
5.  Whether the database accepts connections from the Docker host.
6.  Firewall rules and network routing.
7.  Whether the selected connector is marked Ready or Preview.

For a PostgreSQL database on the host computer, the database
administrator may need to review its listener and client-access
configuration. Make only the network-access changes required for your
environment; do not use broad access rules as a permanent workaround.

If the problem persists, inspect the application logs:

``` bash
docker compose --env-file .env.open logs app --tail 80
```

Do not share passwords, API keys or the contents of `.env.open` when
requesting support.

## 4. Run discovery and profiling

After a connection test succeeds, use **Connect & run → Manual Run**.

The Open Source edition can manually run the available source-reading
phases, including:

-   Relationship discovery
-   Profiling
-   Data quality
-   Catalog discovery

Runs are initiated manually. They are not scheduled automatically.
Starting a run is an administrator action; other users, where applicable
in the installed configuration, can view results without starting runs.

Run the process again when the source structure or data changes and you
want refreshed discovery or profiling results.

## 5. Local files and landed data

The Open Source edition supports landing data to files on the machine
where MagnifyData is installed.

The available landing formats are:

-   Parquet
-   CSV
-   Iceberg

Landed files are written to the installation's `byod_data` folder. The
Docker deployment keeps this folder on the host machine so the files
persist when the application container is rebuilt.

The Open Source edition's landing capability is local-file landing. It
does not provide target-database landing or the full version's
transformation and data-layer pipeline.

Back up `byod_data` separately from the application database and
`.env.open`.

## 6. Use landed data in Data Explorer

By default, the Open Source edition's Explorer reads live PostgreSQL and
MySQL source databases.

To query the local landed files instead, set the following in
`.env.open`:

``` dotenv
BYOD_EXPLORER_MODE=landed
```

Then apply the configuration:

``` bash
docker compose --env-file .env.open up -d
```

Explorer will use the landed local files. Confirm that landing has
completed and that the expected files exist in `byod_data`.

To return Explorer to live source mode, remove the setting or set it to
`source`, then restart the services using the same Compose command.

Explorer is read-only. It permits a single-table `SELECT` query and does
not provide write access to connected source databases.

## 7. Connectors and capabilities outside this edition

The Open Source edition does not include the full version's
remote-folder and cloud/SaaS source integrations. These include remote
locations such as SFTP, S3, Azure and Google Cloud Storage, as well as
cloud and SaaS application connectors.

The Open Source edition also does not provide:

-   Target database connections for landing.
-   Database-to-database ingestion.
-   Transformation pipelines and data layers.
-   Scheduled connector runs or alerts.

The connection interface should be used to confirm the actual
availability and capabilities of each connector in the release you have
installed.

## 8. Operational recommendations

-   Test each connection before running discovery or profiling.
-   Use dedicated, least-privilege database credentials.
-   Keep connection credentials and `.env.open` private.
-   Prefer a private network path between MagnifyData and source
    databases.
-   Re-test connections after changing database credentials, network
    rules or server configuration.
-   Back up `byod_data` if you use local landing.
-   Treat Preview connectors as unverified until tested in your own
    environment.
-   Do not assume that a successful connection test proves every
    connector capability works; validate the operations you intend to
    use.
