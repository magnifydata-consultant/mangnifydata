"""
engines/registry.py: THE ENGINE REGISTRY, in code.

One entry per database engine, holding everything the rest of the product
needs to know about it -- instead of `if dialect == ... elif ...` scattered
through the modules. A saved connection (`connection_metadata`) stores only
its own values (engine, host, database, scope, encrypted credential); the
rest comes from here.

Each entry has:
  identity -- id, display name, family, tier, the aliases a stored
               `connection_metadata.type` may use ("postgres" -> postgresql)
  transport -- how a connection is OPENED: SQLAlchemy driver, default port,
               the connection fields a person fills in, the login methods
               allowed (password / key pair / service principal
               token, each with its own fields), the TLS modes offered and
               how each becomes driver arguments, the connect-timeout keyword
  dialect   -- how we TALK to it once open: SQLAlchemy / sqlglot dialect,
               identifier quoting, row limiting, two- or three-level names,
               which query pack it reads its catalog with
  scope     -- what a connection can be limited to (schemas, databases ...)
  cost -- none / per query / shared capacity
  status -- per level: verified / tested with a stand-in
               built, not tested / not offered -- with a note; shown to
               people later (the create-connection screen, block 3)

Statuses are claims about tests: an entry says "verified" only for what the
suite (or a recorded run on a real engine) proves. Not a conflict with
("nothing hard-coded"): that rule is about tenants and test benches; a port
or a catalog query is a fact about an engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Levels and statuses
# ---------------------------------------------------------------------------
LEVELS = {
    "L1": "connect and test",
    "L2": "discover tables, columns and keys",
    "L3": "evidence: comments, views, checks, unique keys, enums",
    "L4": "profiling and facts",
    "L5": "use as a target",
}

VERIFIED = "verified"
STAND_IN = "tested_with_stand_in"
BUILT_NOT_TESTED = "built_not_tested"
NOT_OFFERED = "not_offered"
STATES = (VERIFIED, STAND_IN, BUILT_NOT_TESTED, NOT_OFFERED)


@dataclass(frozen=True)
class LevelStatus:
    state: str
    note: str = ""

    def __post_init__(self):
        if self.state not in STATES:
            raise ValueError(f"unknown status {self.state!r}")


@dataclass(frozen=True)
class Field:
    """One field a person fills in for this engine (the create-connection form is drawn from these, block 3)."""
    name: str            # the connection_metadata column it is stored in
    label: str
    required: bool = True
    secret: bool = False
    column: bool = True      # False: kept in connection_metadata.options (e.g. a Snowflake account)


@dataclass(frozen=True)
class LoginMethod:
    """one way of logging in, with the fields it needs. Secret fields are stored
    encrypted and never shown again -- only replaced."""
    id: str
    label: str
    fields: Tuple[Field, ...]

    @property
    def secret_fields(self) -> Tuple[str, ...]:
        return tuple(f.name for f in self.fields if f.secret)

    @property
    def plain_fields(self) -> Tuple[str, ...]:
        return tuple(f.name for f in self.fields if not f.secret)


LOGIN_METHODS: Dict[str, LoginMethod] = {
    "password": LoginMethod("password", "User name and password", (
        Field("username", "User name"), Field("password", "Password", secret=True))),
    "key_pair": LoginMethod("key_pair", "Key pair", (
        Field("username", "User name"), Field("private_key", "Private key (PEM)", secret=True),
        Field("private_key_passphrase", "Key passphrase", required=False, secret=True))),
    "service_principal": LoginMethod("service_principal", "Service principal", (
        Field("directory_id", "Directory (tenant) ID"), Field("client_id", "Application (client) ID"),
        Field("client_secret", "Client secret", secret=True))),
    "token": LoginMethod("token", "Access token", (Field("token", "Access token", secret=True),)),
    # (remote file locations)
    "access_key": LoginMethod("access_key", "Access key", (
        Field("access_key_id", "Access key ID"), Field("secret_access_key", "Secret access key", secret=True),
        Field("session_token", "Session token", required=False, secret=True))),
    "account_key": LoginMethod("account_key", "Storage account key", (
        Field("account_name", "Storage account name"), Field("account_key", "Account key", secret=True))),
    "service_account_key": LoginMethod("service_account_key", "Service account key (JSON)", (
        Field("key_json", "Service account key (the JSON file's content)", secret=True),)),
    "none": LoginMethod("none", "No login (an emulator or a public bucket, with an endpoint)", ()),
    # (SaaS apps over OData): an OAuth client-credentials grant at a token URL (SAP BTP, others)
    "oauth_client": LoginMethod("oauth_client", "OAuth client (client credentials)", (
        Field("token_url", "Token URL"), Field("client_id", "Client ID"), Field("client_secret", "Client secret", secret=True),
        Field("scope", "Scope", required=False))),
}

# TLS modes, the same words for every engine. Which ones an engine offers is in its transport.
TLS_MODES = {
    "off": "no encryption",
    "prefer": "encrypted when the server offers it, otherwise not (silently)",
    "require": "always encrypted; the server's certificate is not checked",
    "verify": "always encrypted, and the server's certificate and name are checked",
}


@dataclass(frozen=True)
class Transport:
    driver: str                          # SQLAlchemy drivername, e.g. "postgresql+psycopg2"
    default_port: Optional[int]
    fields: Tuple[Field, ...]            # the CONNECTION's own fields (the login method brings its own)
    login_methods: Tuple[str, ...]       # ids in LOGIN_METHODS this engine offers today
    tls: str                             # what happens when a connection sets no TLS mode -- plain words
    timeout_arg: Optional[str]           # the driver's connect-timeout keyword, None = unknown / not set
    tls_modes: Tuple[str, ...] = ()      # TLS_MODES this engine's driver can do; () = not offered yet
    tls_new_default: Optional[str] = None  # what a NEW connection gets (TLS on by default)
    tls_args: Optional[Callable[[str, Optional[str]], Dict[str, Any]]] = None  # (mode, ca file) -> driver args
    # engines reached through their vendor's own DB-API driver (no SQLAlchemy dialect):
    # (connection row, its options, login method, login fields, timeout) -> a DB-API connection
    dbapi: Optional[Callable[[Dict[str, Any], Dict[str, Any], str, Dict[str, Any], int], Any]] = None
    paramstyle: str = "named"
    # changes to the standard URL (connection row -> URL.create keyword overrides), e.g. the
    # ODBC driver's name for SQL Server, the service name for Oracle
    url_extra: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None


@dataclass(frozen=True)
class Dialect:
    sqlalchemy: str                      # SQLAlchemy dialect name
    sqlglot: str                         # sqlglot dialect name
    quote_open: str
    quote_close: str
    name_levels: int                     # 2 = schema.table, 3 = database.schema.table
    limit_style: str                     # "limit" | "top" | "fetch_first"
    pack: Optional[str]                  # query-pack folder (query_packs/<pack>/); None = no pack yet
    type_labels: Optional[str]           # how stored type labels are made from the pack ("postgresql", "mysql")
    identifier_case: Optional[str] = None  # "upper": unquoted names are upper-case (Snowflake) -- scopes folded


@dataclass(frozen=True)
class Engine:
    id: str
    name: str
    family: str
    tier: int
    aliases: Tuple[str, ...]
    transport: Transport
    dialect: Dialect
    scope: Tuple[str, ...]               # what a connection's scope names: ("schema",) / ("database",) ...
    default_scope: Callable[[Dict], Optional[str]]
    cost_model: str                      # "none" | "per_query" | "shared_capacity"
    status: Dict[str, LevelStatus] = field(default_factory=dict)

    def status_of(self, level: str) -> LevelStatus:
        return self.status.get(level, LevelStatus(NOT_OFFERED, "not assessed"))


# ---------------------------------------------------------------------------
# Shared field sets
# ---------------------------------------------------------------------------
_HOST_FIELDS = (
    Field("host", "Server address"),
    Field("port", "Port", required=False),
    Field("database", "Database"),
    Field("schema", "Schema", required=False),
)


def _pg_tls(mode: str, ca_file: Optional[str]) -> Dict[str, Any]:
    """libpq's sslmode. 'verify' checks the certificate against ca_file, or the system's trusted roots."""
    if mode == "verify":
        return {"sslmode": "verify-full", "sslrootcert": ca_file or "system"}
    return {"sslmode": {"off": "disable", "prefer": "prefer", "require": "require"}[mode]}


def _mysql_tls(mode: str, ca_file: Optional[str]) -> Dict[str, Any]:
    """PyMySQL takes an SSLContext. Its own default already encrypts when the server offers it (2.2), but it has
    no explicit mode that falls back to plain -- so MySQL offers off / require / verify, and 'not set' = the
    driver's default."""
    import ssl
    if mode == "off":
        return {"ssl_disabled": True}
    if mode == "require":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return {"ssl": ctx}
    return {"ssl": ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()}


def _pg_scope(conn: Dict) -> Optional[str]:
    return conn.get("schema") or "public"


def _mysql_scope(conn: Dict) -> Optional[str]:
    # MySQL has no schema separate from the database (source.py, found by testing against a real MySQL)
    return conn.get("schema") or conn.get("database")


def _dbo_scope(conn: Dict) -> Optional[str]:
    return conn.get("schema") or "dbo"


def _oracle_scope(conn: Dict) -> Optional[str]:
    return conn.get("schema") or conn.get("username")


# ---------------------------------------------------------------------------
# The entries
# ---------------------------------------------------------------------------
def _snowflake_connect(conn: Dict[str, Any], o: Dict[str, Any], method: str, login: Dict[str, Any], timeout: int):
    import snowflake.connector
    kw = {"account": o.get("account"), "user": login.get("username"), "warehouse": o.get("warehouse") or None,
          "role": o.get("role") or None, "database": conn.get("database") or None, "schema": conn.get("schema") or None,
          "login_timeout": timeout, "network_timeout": max(timeout * 6, 60), "application": "MagnifyData"}
    if method == "key_pair":
        from cryptography.hazmat.primitives import serialization
        pw = login.get("private_key_passphrase")
        key = serialization.load_pem_private_key(login["private_key"].encode(), password=pw.encode() if pw else None)
        kw["private_key"] = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption())
    else:
        kw["password"] = login.get("password")
    return snowflake.connector.connect(**{k: v for k, v in kw.items() if v is not None})


def _databricks_connect(conn: Dict[str, Any], o: Dict[str, Any], method: str, login: Dict[str, Any], timeout: int):
    from databricks import sql as dbsql
    return dbsql.connect(server_hostname=conn.get("host"), http_path=o.get("http_path"), access_token=login.get("token"),
                         catalog=conn.get("database") or None, schema=conn.get("schema") or None,
                         _socket_timeout=max(timeout * 6, 60),
                         # the driver's own default retries an unreachable workspace for many minutes -- a run would
                         # hang (found in testing); bounded like every other engine's connect timeout
                         _retry_stop_after_attempts_count=2, _retry_stop_after_attempts_duration=float(timeout * 3))


def _fabric_connect(conn: Dict[str, Any], o: Dict[str, Any], method: str, login: Dict[str, Any], timeout: int):
    import pyodbc
    cs = (f"Driver={{ODBC Driver 18 for SQL Server}};Server=tcp:{conn.get('host')},1433;Database={conn.get('database')};"
          f"Encrypt=yes;TrustServerCertificate=no;Authentication=ActiveDirectoryServicePrincipal;"
          f"UID={login.get('client_id')};PWD={login.get('client_secret')};Connection Timeout={timeout}")
    return pyodbc.connect(cs, timeout=timeout)


def _sqlserver_url_extra(conn: Dict[str, Any]) -> Dict[str, Any]:
    """name Microsoft's ODBC Driver 18 (without it pyodbc looks for a configured data source)."""
    return {"query": {"driver": "ODBC Driver 18 for SQL Server"}}


def _sqlserver_tls(mode: str, ca_file: Optional[str]) -> Dict[str, Any]:
    """ODBC Driver 18 encrypts by default AND checks the certificate. 'require' = encrypted, the certificate
    not checked (a server with a self-signed certificate, e.g. a test container); 'verify' = encrypted and checked."""
    return {"off": {"Encrypt": "no"}, "require": {"Encrypt": "yes", "TrustServerCertificate": "yes"},
            "verify": {"Encrypt": "yes", "TrustServerCertificate": "no"}}[mode]


def _oracle_url_extra(conn: Dict[str, Any]) -> Dict[str, Any]:
    """the 'database' field is the SERVICE name (e.g. FREEPDB1, ORCLPDB1) -- python-oracledb, thin mode."""
    svc = (conn.get("database") or "").strip()
    return {"database": None, "query": {"service_name": svc}} if svc else {}


_ENGINES: Tuple[Engine, ...] = (
    Engine(
        id="postgresql", name="PostgreSQL", family="postgresql", tier=0,
        aliases=("postgresql", "postgres"),
        transport=Transport(driver="postgresql+psycopg2", default_port=5432, fields=_HOST_FIELDS,
                            login_methods=("password",),
                            tls="the driver's default (sslmode 'prefer': encrypted when the server offers it)",
                            timeout_arg="connect_timeout", tls_modes=("off", "prefer", "require", "verify"),
                            tls_new_default="require", tls_args=_pg_tls),
        dialect=Dialect(sqlalchemy="postgresql", sqlglot="postgres", quote_open='"', quote_close='"',
                        name_levels=2, limit_style="limit", pack="postgresql", type_labels="postgresql"),
        scope=("schema",), default_scope=_pg_scope, cost_model="none",
        status={
            "L1": LevelStatus(VERIFIED, "real PostgreSQL 16 in the test suite; the user's PostgreSQL 17"),
            "L2": LevelStatus(VERIFIED, "query pack, identical to the earlier discovery on the parity fixtures and on the stored labels of a real workspace"),
            "L3": LevelStatus(VERIFIED, "query pack: comments, views, check constraints, unique keys, enums"),
            "L4": LevelStatus(VERIFIED, "profiling, metric and analytical facts on the user's data"),
            "L5": LevelStatus(VERIFIED, "ingestion and transformation targets"),
        },
    ),
    Engine(
        id="mysql", name="MySQL", family="mysql", tier=0,
        aliases=("mysql",),
        transport=Transport(driver="mysql+pymysql", default_port=3306, fields=_HOST_FIELDS,
                            login_methods=("password",),
                            tls="the driver's default (PyMySQL 2.2 encrypts when the server offers it; older versions may not -- the connection test shows what a session really uses)",
                            timeout_arg="connect_timeout", tls_modes=("off", "require", "verify"),
                            tls_new_default="require", tls_args=_mysql_tls),
        dialect=Dialect(sqlalchemy="mysql", sqlglot="mysql", quote_open="`", quote_close="`",
                        name_levels=2, limit_style="limit", pack="mysql", type_labels="mysql"),
        scope=("database",), default_scope=_mysql_scope, cost_model="none",
        status={
            "L1": LevelStatus(VERIFIED, "real MySQL 8.0 in the test suite"),
            "L2": LevelStatus(VERIFIED, "query pack, identical to the earlier discovery on the parity fixture"),
            "L3": LevelStatus(VERIFIED, "query pack: comments, views, unique keys, enums; check constraints from MySQL 8.0.16"),
            "L4": LevelStatus(VERIFIED, "profiling; business-rule and data-quality checks still write PostgreSQL-only SQL"),
            "L5": LevelStatus(VERIFIED, "MySQL -> MySQL merge loads (#125)"),
        },
    ),
    Engine(
        id="sqlserver", name="SQL Server", family="sqlserver", tier=0,
        aliases=("sqlserver", "mssql"),
        transport=Transport(driver="mssql+pyodbc", default_port=1433, fields=_HOST_FIELDS,
                            login_methods=("password",),
                            tls="ODBC Driver 18's default: encrypted, the certificate checked",
                            timeout_arg=None, tls_modes=("off", "require", "verify"), tls_new_default="verify",
                            tls_args=_sqlserver_tls, url_extra=_sqlserver_url_extra),
        dialect=Dialect(sqlalchemy="mssql", sqlglot="tsql", quote_open='"', quote_close='"',
                        name_levels=2, limit_style="top", pack=None, type_labels=None),
        scope=("schema",), default_scope=_dbo_scope, cost_model="none",
        status={
            "L1": LevelStatus(BUILT_NOT_TESTED, "ODBC Driver 18 (in the images since #353); the driver named in the "
                                                "URL since #356 -- test it with the SQL Server test container"),
            "L2": LevelStatus(BUILT_NOT_TESTED, "SQLAlchemy inspector fallback; no query pack yet"),
            "L3": LevelStatus(NOT_OFFERED, "no evidence reader yet"),
            "L4": LevelStatus(BUILT_NOT_TESTED, "never run"),
            "L5": LevelStatus(BUILT_NOT_TESTED, "never run"),
        },
    ),
    Engine(
        id="oracle", name="Oracle", family="oracle", tier=0,
        aliases=("oracle",),
        transport=Transport(driver="oracle+oracledb", default_port=1521, fields=(
                                Field("host", "Server address"), Field("port", "Port", required=False),
                                Field("database", "Service name (e.g. FREEPDB1)"), Field("schema", "Schema", required=False)),
                            login_methods=("password",), tls="the driver's default (TLS modes not offered yet)",
                            timeout_arg=None, url_extra=_oracle_url_extra),
        dialect=Dialect(sqlalchemy="oracle", sqlglot="oracle", quote_open='"', quote_close='"',
                        name_levels=2, limit_style="fetch_first", pack=None, type_labels=None),
        scope=("schema",), default_scope=_oracle_scope, cost_model="none",
        status={
            "L1": LevelStatus(BUILT_NOT_TESTED, "python-oracledb (thin mode, no Oracle client) since #356, installed "
                                                "from the requirement files since #419; the login worked on the "
                                                "user's machine with the driver added by hand (#416) -- re-test on "
                                                "the rebuilt image"),
            "L2": LevelStatus(BUILT_NOT_TESTED, "SQLAlchemy inspector fallback; no query pack yet"),
            "L3": LevelStatus(NOT_OFFERED, "no evidence reader yet"),
            "L4": LevelStatus(BUILT_NOT_TESTED, "never run"),
            "L5": LevelStatus(BUILT_NOT_TESTED, "never run"),
        },
    ),
)

_ENGINES = _ENGINES + (
    Engine(
        id="snowflake", name="Snowflake", family="snowflake", tier=1, aliases=("snowflake",),
        transport=Transport(driver="snowflake", default_port=None,
                            fields=(Field("account", "Account identifier (orgname-account)", column=False),
                                    Field("warehouse", "Warehouse", column=False),
                                    Field("role", "Role", required=False, column=False),
                                    Field("database", "Database"), Field("schema", "Schema", required=False)),
                            login_methods=("key_pair", "password"), tls="always encrypted (the service requires it)",
                            timeout_arg=None, dbapi=_snowflake_connect, paramstyle="pyformat"),
        dialect=Dialect(sqlalchemy="snowflake", sqlglot="snowflake", quote_open='"', quote_close='"', name_levels=3,
                        limit_style="limit", pack="snowflake", type_labels=None, identifier_case="upper"),
        scope=("schema",), default_scope=lambda c: (c.get("schema") or "PUBLIC"), cost_model="per_query",
        status={"L1": LevelStatus(STAND_IN, "fakesnow (a Snowflake emulator); key pair or password"),
                "L2": LevelStatus(STAND_IN, "tables, views, columns via fakesnow; keys: Snowflake does not list key "
                                            "columns in its information schema -- not supported"),
                "L3": LevelStatus(STAND_IN, "comments and view definitions via fakesnow"),
                # the status line was left at "not offered"
                "L4": LevelStatus(STAND_IN, "profiling from a sample (marked as such); facts computed exactly under "
                                            "the cost guard -- via fakesnow"),
                "L5": LevelStatus(NOT_OFFERED, "not a landing target yet")},
    ),
    Engine(
        id="databricks", name="Databricks", family="databricks", tier=1, aliases=("databricks",),
        transport=Transport(driver="databricks", default_port=443,
                            fields=(Field("host", "Server hostname (adb-....azuredatabricks.net)"),
                                    Field("http_path", "HTTP path of the SQL warehouse", column=False),
                                    Field("database", "Catalog (Unity Catalog)"), Field("schema", "Schema", required=False)),
                            login_methods=("token",), tls="always encrypted (HTTPS)", timeout_arg=None,
                            dbapi=_databricks_connect, paramstyle="named"),
        dialect=Dialect(sqlalchemy="databricks", sqlglot="databricks", quote_open="`", quote_close="`", name_levels=3,
                        limit_style="limit", pack="databricks", type_labels=None),
        scope=("schema",), default_scope=lambda c: (c.get("schema") or "default"), cost_model="shared_capacity",
        status={"L1": LevelStatus(BUILT_NOT_TESTED, "personal access token; needs a real workspace"),
                "L2": LevelStatus(BUILT_NOT_TESTED, "Unity Catalog information schema pack; syntax-checked only"),
                "L3": LevelStatus(BUILT_NOT_TESTED, "comments, views; syntax-checked only"),
                "L4": LevelStatus(BUILT_NOT_TESTED, "facts' SQL checked by its grammar; profiling's per-column SQL "
                                                    "still casts to 'text', which Databricks does not have (#362)"),
                "L5": LevelStatus(NOT_OFFERED, "not a landing target yet")},
    ),
    Engine(
        id="fabric", name="Microsoft Fabric (Warehouse / Lakehouse SQL endpoint)", family="sqlserver", tier=1,
        aliases=("fabric",),
        transport=Transport(driver="fabric", default_port=1433,
                            fields=(Field("host", "SQL connection string (....datawarehouse.fabric.microsoft.com)"),
                                    Field("database", "Warehouse or Lakehouse"), Field("schema", "Schema", required=False)),
                            login_methods=("service_principal",), tls="always encrypted (Encrypt=yes)", timeout_arg=None,
                            dbapi=_fabric_connect, paramstyle="qmark"),
        dialect=Dialect(sqlalchemy="mssql", sqlglot="tsql", quote_open='"', quote_close='"', name_levels=3,
                        limit_style="top", pack="fabric", type_labels=None),
        scope=("schema",), default_scope=lambda c: (c.get("schema") or "dbo"), cost_model="shared_capacity",
        status={"L1": LevelStatus(BUILT_NOT_TESTED, "service principal through Microsoft ODBC Driver 18 -- the driver "
                                                    "is not in the image yet (IMPLEMENTATION.md) and needs a real tenant"),
                "L2": LevelStatus(BUILT_NOT_TESTED, "T-SQL information schema pack; syntax-checked only"),
                "L3": LevelStatus(BUILT_NOT_TESTED, "views, unique keys, check constraints; syntax-checked only"),
                "L4": LevelStatus(BUILT_NOT_TESTED, "facts' SQL checked by its grammar; profiling's per-column SQL "
                                                    "still uses PostgreSQL casts (::) and LENGTH, which T-SQL refuses "
                                                    "(#362)"),
                "L5": LevelStatus(NOT_OFFERED, "not a landing target yet")},
    ),
)

_BY_ID: Dict[str, Engine] = {e.id: e for e in _ENGINES}
_BY_ALIAS: Dict[str, Engine] = {a: e for e in _ENGINES for a in e.aliases}
_BY_DRIVER: Dict[str, Engine] = {e.transport.driver: e for e in _ENGINES}


class UnknownEngine(ValueError):
    pass


def all_engines() -> List[Engine]:
    return list(_ENGINES)


def get(engine_id: str) -> Engine:
    try:
        return _BY_ID[engine_id]
    except KeyError:
        raise UnknownEngine(f"unknown engine {engine_id!r}") from None


def resolve(conn_type: Optional[str]) -> Engine:
    """The engine for a stored `connection_metadata.type` (any alias, any case). THE one place aliases resolve."""
    key = (conn_type or "").strip().lower()
    try:
        return _BY_ALIAS[key]
    except KeyError:
        raise UnknownEngine(f"Unsupported source type '{conn_type}'") from None


def for_url(sqlalchemy_url: str) -> Optional[Engine]:
    """The engine a SQLAlchemy URL string belongs to (by its drivername), or None."""
    drivername = (sqlalchemy_url or "").split("://", 1)[0]
    if drivername in _BY_DRIVER:
        return _BY_DRIVER[drivername]
    base = drivername.split("+", 1)[0]
    return next((e for e in _ENGINES if e.dialect.sqlalchemy == base), None)


# ---------------------------------------------------------------------------
# FILES -- two axes, separate entries. A LOCATION is where files are (transport); a
# FORMAT is how one file is read (dialect). Any location can hold any format; adding a location does not redo a
# format. Each has the same honest status words as an engine.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FileLocation:
    id: str
    name: str
    status: LevelStatus


@dataclass(frozen=True)
class FileFormat:
    id: str
    name: str
    extensions: Tuple[str, ...]
    status: LevelStatus


LOCATIONS: Dict[str, FileLocation] = {
    "managed_folder": FileLocation("managed_folder", "MagnifyData-managed folder (uploads and drops)",
                                   LevelStatus(VERIFIED, "files/<workspace>/<connection>/inbox; the upload screen is block 2")),
    "sftp": FileLocation("sftp", "SFTP", LevelStatus(STAND_IN, "a real OpenSSH server; password or key pair; the host "
                                                             "key pinned (#351)")),
    "s3": FileLocation("s3", "Amazon S3 (and S3-compatible: MinIO ...)", LevelStatus(STAND_IN, "moto; access key (#351)")),
    "azure_blob": FileLocation("azure_blob", "Azure Blob / Data Lake Gen2 (also Fabric OneLake)",
                               LevelStatus(STAND_IN, "Azurite; account key or SAS token -- a service principal is built "
                                                     "but needs a real Entra tenant to test (#351)")),
    "gcs": FileLocation("gcs", "Google Cloud Storage", LevelStatus(STAND_IN, "fake-gcs-server; service account key (#351)")),
}

FORMATS: Dict[str, FileFormat] = {
    "csv": FileFormat("csv", "CSV / TSV / delimited text", (".csv", ".tsv", ".txt"),
                      LevelStatus(VERIFIED, "delimiter, quoting, header row, UTF-8 or Windows-1252")),
    "excel": FileFormat("excel", "Excel workbook", (".xlsx", ".xlsm"),
                        LevelStatus(VERIFIED, "sheets (also hidden), title and total rows, several tables per sheet, "
                                              "formulas read as values, merged cells reported; .xls not read")),
    "parquet": FileFormat("parquet", "Parquet", (".parquet",), LevelStatus(VERIFIED, "typed by the file")),
    # typed by the file, read through Arrow like Parquet
    "avro": FileFormat("avro", "Avro", (".avro",), LevelStatus(VERIFIED, "typed by the file's schema (fastavro)")),
    "orc": FileFormat("orc", "ORC", (".orc",), LevelStatus(VERIFIED, "typed by the file (Arrow)")),
    "xls": FileFormat("xls", "Old Excel workbook (.xls, Excel 97-2003)", (".xls",),
                      LevelStatus(VERIFIED, "sheets (also hidden), title and total rows, several tables per sheet, "
                                            "dates; read with xlrd")),
    "delta": FileFormat("delta", "Delta table (a folder with _delta_log)", (),
                        LevelStatus(VERIFIED, "the current version of the table; a folder in the inbox, or a .zip of it")),
    "iceberg": FileFormat("iceberg", "Iceberg table", (),
                          LevelStatus(NOT_OFFERED, "an Iceberg table keeps ABSOLUTE file paths in its metadata, so a "
                                                   "copied or uploaded folder cannot be read -- Iceberg is read where it "
                                                   "lives, through its catalog: SaaS apps -> Apache Iceberg (#358)")),
    "json": FileFormat("json", "JSON / JSON Lines", (".json", ".jsonl", ".ndjson"),
                       LevelStatus(VERIFIED, "one array, JSON Lines (both streamed) or records inside an object; lists "
                                             "-> child tables, objects -> flattened / own table / JSON column (#350)")),
}


def format_for(file_name: str, path: Optional[str] = None) -> Optional[FileFormat]:
    """The format a file's extension says -- or, for a FOLDER (`path`), a Delta table when it has a _delta_log --
    or None (not a format we read)."""
    import os as _os
    if path and _os.path.isdir(path):
        return FORMATS["delta"] if _os.path.isdir(_os.path.join(path, "_delta_log")) else None
    low = file_name.lower()
    return next((f for f in FORMATS.values() if f.extensions and low.endswith(f.extensions)), None)



# ---------------------------------------------------------------------------
# SaaS APPS read over OData -- one transport, one entry per app (what its service URL
# looks like, which logins it takes, where an incremental sync finds "modified since"). The service's own
# $metadata is the catalog; the data lands in a PostgreSQL TARGET schema, like files.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ApiSource:
    id: str
    name: str
    url_hint: str
    login_methods: Tuple[str, ...]
    modified_fields: Tuple[str, ...]      # tried in order for an incremental sync
    status: LevelStatus


_ODATA_NOTE = ("OData v4 / v2 against a local OData service written for the tests (metadata, paging, filters, "
               "throttling, both logins) -- never run against the real app")
API_SOURCES: Dict[str, ApiSource] = {
    "dataverse": ApiSource("dataverse", "Dynamics 365 / Dataverse (Sales, Customer Service, Power Apps)",
                           "https://<org>.crm.dynamics.com/api/data/v9.2", ("service_principal",),
                           ("modifiedon",), LevelStatus(STAND_IN, _ODATA_NOTE)),
    "dynamics_fo": ApiSource("dynamics_fo", "Dynamics 365 Finance & Operations",
                             "https://<env>.operations.dynamics.com/data", ("service_principal",),
                             ("ModifiedDateTime", "modifieddatetime"), LevelStatus(STAND_IN, _ODATA_NOTE)),
    "business_central": ApiSource("business_central", "Dynamics 365 Business Central",
                                  "https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>/api/v2.0",
                                  ("service_principal",), ("lastModifiedDateTime",), LevelStatus(STAND_IN, _ODATA_NOTE)),
    "sap_s4hana": ApiSource("sap_s4hana", "SAP S/4HANA (OData v2 / v4 services)",
                            "https://<host>/sap/opu/odata/sap/<SERVICE>", ("password", "oauth_client"),
                            ("LastChangeDateTime", "LastChangeDate", "ChangedOn"), LevelStatus(STAND_IN, _ODATA_NOTE)),
    "odata": ApiSource("odata", "Any other OData v4 / v2 service", "https://<host>/<service root>",
                       ("service_principal", "oauth_client", "password", "token"), (), LevelStatus(STAND_IN, _ODATA_NOTE)),
    # direct REST adapters (not dlt): types from the apps' own describe / properties APIs
    # Iceberg tables read WHERE THEY LIVE, through their catalog (never as copied files)
    "iceberg": ApiSource("iceberg", "Apache Iceberg (through its catalog: SQL or REST)",
                         "https://<rest catalog>  or  postgresql://<host>/<catalog db>  or  sqlite:///<path>",
                         ("none", "password", "token", "oauth_client"), (),
                         LevelStatus(STAND_IN, "a real SQL catalog (pyiceberg) with real Iceberg tables; a REST "
                                               "catalog is built but needs a real one to test")),
    "salesforce": ApiSource("salesforce", "Salesforce", "https://<my-domain>.my.salesforce.com", ("oauth_client",),
                            ("SystemModstamp", "LastModifiedDate"),
                            LevelStatus(STAND_IN, "REST API (describe, SOQL with nextRecordsUrl, SystemModstamp) against "
                                                  "a local stand-in written for the tests -- never a real org")),
    "hubspot": ApiSource("hubspot", "HubSpot", "https://api.hubapi.com", ("token",),
                         ("hs_lastmodifieddate", "lastmodifieddate"),
                         LevelStatus(STAND_IN, "CRM v3 (properties, objects with paging, search since a date) against a "
                                               "local stand-in written for the tests -- never a real portal")),
}



# ---------------------------------------------------------------------------
# DuckDB / MotherDuck, and the tier-1 engines as HONEST entries: the MySQL-compatible
# and PostgreSQL-compatible engines reuse the verified packs; each says what was really run.
# ---------------------------------------------------------------------------
def _duckdb_connect(conn: Dict[str, Any], opts: Dict[str, Any], method: str, login: Dict[str, Any], timeout: int):
    """A DuckDB file on the server (database = its path; opened READ-ONLY), or MotherDuck (database = md:<name>,
    the token from the login -- never in a URL)."""
    import duckdb
    db = (conn.get("database") or "").strip()
    if db.startswith("md:"):
        return duckdb.connect(db, config={"motherduck_token": login.get("token") or ""})
    return duckdb.connect(db, read_only=True)


_PGLIKE = next(e for e in _ENGINES if e.id == "postgresql")
_MYLIKE = next(e for e in _ENGINES if e.id == "mysql")


def _variant(base: Engine, eid: str, name: str, aliases: Tuple[str, ...], status: Dict[str, LevelStatus],
             family: Optional[str] = None) -> Engine:
    import dataclasses as _dc
    return _dc.replace(base, id=eid, name=name, family=family or base.family, tier=1, aliases=aliases,
                       status=status)


def _same(note_l1: str, rest: str) -> Dict[str, LevelStatus]:
    return {"L1": LevelStatus(BUILT_NOT_TESTED, note_l1), "L2": LevelStatus(BUILT_NOT_TESTED, rest),
            "L3": LevelStatus(BUILT_NOT_TESTED, rest), "L4": LevelStatus(BUILT_NOT_TESTED, "never run"),
            "L5": LevelStatus(NOT_OFFERED, "not offered as a target yet")}


def _stand_in(what: str) -> Dict[str, LevelStatus]:
    return {"L1": LevelStatus(STAND_IN, what), "L2": LevelStatus(STAND_IN, what), "L3": LevelStatus(STAND_IN, what),
            "L4": LevelStatus(STAND_IN, what), "L5": LevelStatus(NOT_OFFERED, "not offered as a target yet")}


_ENGINES = _ENGINES + (
    Engine(
        id="duckdb", name="DuckDB / MotherDuck", family="duckdb", tier=1, aliases=("duckdb", "motherduck"),
        transport=Transport(driver="duckdb", default_port=None, fields=(
            Field("database", "File path on the server, or md:<database> for MotherDuck"),
            Field("schema", "Schema", required=False)),
            login_methods=("none", "token"), tls="a local file; MotherDuck over HTTPS", timeout_arg=None,
            dbapi=_duckdb_connect, paramstyle="qmark"),
        dialect=Dialect(sqlalchemy="duckdb", sqlglot="duckdb", quote_open='"', quote_close='"', name_levels=3,
                        limit_style="limit", pack="duckdb", type_labels=None),
        scope=("schema",), default_scope=lambda c: c.get("schema") or "main", cost_model="none",
        status={"L1": LevelStatus(VERIFIED, "a real DuckDB file (read-only); MotherDuck needs an account to test"),
                "L2": LevelStatus(VERIFIED, "query pack (information_schema + duckdb_constraints) on a real file"),
                "L3": LevelStatus(VERIFIED, "comments, views, checks, unique keys on a real file"),
                "L4": LevelStatus(VERIFIED, "business-rule and data-quality checks on a real file (#355)"),
                "L5": LevelStatus(NOT_OFFERED, "not offered as a target yet")},
    ),
    # MySQL-compatible -- the MySQL pack
    _variant(_MYLIKE, "mariadb", "MariaDB", ("mariadb",), _same(
        "the MySQL driver and pack; MariaDB cannot run beside MySQL in the test sandbox -- not run",
        "the MySQL query pack (MariaDB keeps the same information_schema); not run")),
    _variant(_MYLIKE, "tidb", "TiDB (incl. TiDB Cloud)", ("tidb",), _same("MySQL protocol; not run",
             "the MySQL query pack; TiDB has no CHECK constraints (they would read as none); not run")),
    _variant(_MYLIKE, "singlestore", "SingleStore", ("singlestore", "memsql"), _same("MySQL protocol; not run",
             "the MySQL query pack; keys and constraints differ (shard / unique keys); not run")),
    _variant(_MYLIKE, "planetscale", "PlanetScale (Vitess)", ("planetscale",), _same(
        "MySQL protocol, TLS required by PlanetScale; not run", "the MySQL query pack; no foreign keys by default; not run")),
    _variant(_MYLIKE, "oceanbase", "OceanBase (MySQL mode)", ("oceanbase",), _same("MySQL protocol; not run",
             "the MySQL query pack; not run")),
    # PostgreSQL-compatible -- the PostgreSQL pack
    _variant(_PGLIKE, "timescaledb", "TimescaleDB", ("timescaledb", "timescale"), _stand_in(
        "a PostgreSQL extension: the PostgreSQL path, tested on plain PostgreSQL (hypertables read as tables)")),
    _variant(_PGLIKE, "citus", "Citus (incl. Azure Cosmos DB for PostgreSQL)", ("citus",), _stand_in(
        "a PostgreSQL extension: the PostgreSQL path, tested on plain PostgreSQL (distributed tables read as tables)")),
    _variant(_PGLIKE, "yugabytedb", "YugabyteDB (YSQL)", ("yugabytedb", "yugabyte"), _same(
        "the PostgreSQL wire protocol; not run",
        "the PostgreSQL pack -- needs YugabyteDB 2.25+ (PostgreSQL 15 base; older versions lack generated-column "
        "metadata); not run")),
    _variant(_PGLIKE, "greenplum", "Greenplum", ("greenplum",), _same(
        "the PostgreSQL wire protocol; not run",
        "the PostgreSQL pack -- needs Greenplum 7 (PostgreSQL 12 base); not run")),
    _variant(_PGLIKE, "cockroachdb", "CockroachDB", ("cockroachdb", "cockroach"),
             {lv: LevelStatus(NOT_OFFERED, "SQLAlchemy's PostgreSQL dialect cannot read CockroachDB's version string -- "
                                           "needs the sqlalchemy-cockroachdb dialect (#355)") for lv in LEVELS}),
    _variant(_PGLIKE, "opengauss", "openGauss / GaussDB", ("opengauss", "gaussdb"),
             {lv: LevelStatus(NOT_OFFERED, "a PostgreSQL 9.2 base: the catalog queries need a pack of its own (#355)")
              for lv in LEVELS}),
)
_BY_ID = {e.id: e for e in _ENGINES}
_BY_ALIAS = {a: e for e in _ENGINES for a in e.aliases}
_BY_DRIVER = {}
for _e in _ENGINES:
    _BY_DRIVER.setdefault(_e.transport.driver, _e)



# ---------------------------------------------------------------------------
# SQLite (tier 2, the one that needs no server): a file on the server, opened READ-ONLY.
# ---------------------------------------------------------------------------
def _sqlite_url_extra(conn: Dict[str, Any]) -> Dict[str, Any]:
    return {"database": f"file:{(conn.get('database') or '').strip()}", "query": {"mode": "ro", "uri": "true"}}


_ENGINES = _ENGINES + (
    Engine(
        id="sqlite", name="SQLite", family="sqlite", tier=2, aliases=("sqlite", "sqlite3"),
        transport=Transport(driver="sqlite", default_port=None,
                            fields=(Field("database", "File path on the server"),),
                            login_methods=("none",), tls="a local file", timeout_arg=None, url_extra=_sqlite_url_extra),
        dialect=Dialect(sqlalchemy="sqlite", sqlglot="sqlite", quote_open='"', quote_close='"', name_levels=2,
                        limit_style="limit", pack="sqlite", type_labels=None),
        scope=("schema",), default_scope=lambda c: "main", cost_model="none",
        status={"L1": LevelStatus(VERIFIED, "a real SQLite file, opened read-only"),
                "L2": LevelStatus(VERIFIED, "query pack (sqlite_master + pragma table functions) on a real file"),
                "L3": LevelStatus(VERIFIED, "views, unique keys; SQLite has no comments or enums, its checks are not "
                                            "listed separately -- said as 'not supported'"),
                "L4": LevelStatus(VERIFIED, "business-rule and data-quality checks (no regular expressions in SQLite)"),
                "L5": LevelStatus(NOT_OFFERED, "not offered as a target")},
    ),
)
_BY_ID = {e.id: e for e in _ENGINES}
_BY_ALIAS = {a: e for e in _ENGINES for a in e.aliases}
_BY_DRIVER.setdefault("sqlite", _ENGINES[-1])
