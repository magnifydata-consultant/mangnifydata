# MagnifyData Scan -- quick start

MagnifyData Scan reads a database's structure and statistics, and writes a report and a set of documents about it:
what data there is, how much of it is personal, what is undocumented, how the tables relate, the quality findings and
how ready the data is for AI. It reads; it never changes your data.

## 1. Set up (once)

You need Docker (Docker Desktop on Windows and macOS). In this folder:

- Windows (PowerShell): `.\scan_setup.ps1`
- macOS / Linux: `./scan_setup.sh`

The first run builds the image (several minutes), starts MagnifyData with its own database, and asks for the
first administrator's e-mail address and password. Then open **http://localhost:5000** and sign in.

The script writes `.env.scan` with random passwords and keys. Keep it: the passwords of the databases you connect
are stored encrypted with the key in it.

Optional -- open-source AI models running on this machine: add `-LocalAI` (Windows) or `--local-ai` (Linux). With an
NVIDIA graphics card also `-Gpu` / `--gpu`. On a Mac, install Ollama itself instead (Docker on a Mac cannot use its
graphics); MagnifyData connects to it. You choose the models later, under AI Configuration.

## 2. Scan a database

From the command line (the password is asked for, never typed into the command):

    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python scan.py --admin you@example.com --workspace "My scan" \
        --engine postgresql --host host.docker.internal --database mydb --schema public --user reader

- A database on this same machine is `host.docker.internal`.
- Other engines: `--engine mysql`, `sqlserver`, `oracle`, `snowflake`, `sqlite` ... (`python connections.py --help`).
- Use a login that can only read.

Or in the browser: Workspace -> New workspace, then Connections -> add a connection.

## 3. Read the report

The report is `exports/scan_<workspace>/index.html` in this folder -- open it in a browser. Every document is next to
it as HTML, PDF, Word and Markdown. In the app: Documents -> Scan report.

## Stop, start, remove

    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan stop        # stop (keeps everything)
    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan start       # start again
    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan down -v     # remove everything, including MagnifyData's own database

Port 5000 must be free; stop any other MagnifyData installation on this machine first.
