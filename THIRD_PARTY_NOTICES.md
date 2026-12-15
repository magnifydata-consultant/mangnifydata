# Third-party notices -- MagnifyData (open-source edition)

MagnifyData (open-source edition) itself is under the licence in LICENSE. It includes, installs or uses the third-party software below, each under its own licence.

## Included in this source tree

### Monaco Editor 0.52.2

- Where: `ui/static/monaco` -- the minified runtime, trimmed to the SQL editor (see ui/static/monaco/LICENSE.md)
- Licence: MIT -- Copyright (c) 2016 - present Microsoft Corporation
- Source: https://github.com/microsoft/monaco-editor
- Licence text: `ui/static/monaco/LICENSE.txt`; notices for the components it includes: `ui/static/monaco/ThirdPartyNotices.txt`

## Installed by the Docker image (Python packages)

Installed from `requirements.txt` and `requirements-added.txt` when the image is built (each with its own dependencies, under their own licences). The version is the one this list was made with.

| Package | Version | Licence |
|---|---|---|
| SQLAlchemy | 2.1.9 | MIT |
| psycopg2-binary | 2.9.13 | LGPL with exceptions |
| python-dotenv | 1.2.3 | BSD-3-Clause |
| pandas | 2.3.3 | BSD 3-Clause License |
| pyarrow | 23.0.1 | Apache-2.0 |
| pyiceberg | 0.12.0 | Apache-2.0 |
| duckdb | 1.5.6 | MIT License |
| sqlglot | 30.33.0 | MIT |
| PyMySQL | 1.2.4 | MIT |
| cryptography | 50.0.1 | Apache-2.0 OR BSD-3-Clause |
| openpyxl | 3.1.5 | MIT |
| tiktoken | 0.14.0 | MIT License |
| reportlab | 5.0.1 | BSD License |
| paramiko | 5.1.0 | LGPL-2.1 |
| boto3 | 1.44.9 | Apache-2.0 |
| azure-storage-blob | 12.31.1 | MIT License |
| azure-identity | 1.27.0 | MIT |
| google-cloud-storage | 3.17.1 | Apache-2.0 |
| snowflake-connector-python | 4.8.1 | Apache-2.0 |
| databricks-sql-connector | 4.9.0 | Apache-2.0 |
| pyodbc | 5.5.0 | MIT-0 |
| requests | 2.34.2 | Apache-2.0 |
| fastavro | 1.13.1 | MIT |
| deltalake | 1.6.6 | Apache-2.0 |
| xlrd | 2.0.2 | BSD |
| oracledb | 26.1.0 | UPL-1.0 OR Apache-2.0 |
| Flask | 3.1.3 | BSD-3-Clause |
| authlib | 1.9.10 | BSD-3-Clause |
| bcrypt | 5.0.0 | Apache-2.0 |
| python-docx | 1.2.0 | MIT |
| jsonschema | 4.26.0 | MIT |
| PyYAML | 6.0.3 | MIT |
| gunicorn | 23.0.0 | MIT |

Used as libraries, unmodified, under the GNU Lesser General Public Licence (or a similar weak-copyleft licence): psycopg2-binary, paramiko. Their source is available from their projects.

## Fetched when the Docker setup is built or started

- **Microsoft ODBC Driver 18 for SQL Server (msodbcsql18)** -- Microsoft's own licence terms (not an open-source licence). The Dockerfile installs it with ACCEPT_EULA=Y, which accepts those terms on behalf of whoever builds the image. It is needed only to reach SQL Server, Azure SQL or Microsoft Fabric. Read Microsoft's licence terms for the driver before building; to build without it, remove the msodbcsql18 lines from the Dockerfile.
- **python:3.11-slim-bookworm (the base image)** -- Python (PSF licence) on Debian 12 -- each Debian package under its own licence.
- **pgvector/pgvector (the database container)** -- PostgreSQL (PostgreSQL Licence) with the pgvector extension (PostgreSQL Licence).
- **ollama/ollama (optional, local AI models)** -- Ollama (MIT). Each model you download carries its own licence, shown when you choose it.
