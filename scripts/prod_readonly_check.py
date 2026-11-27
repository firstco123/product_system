"""Read-only production checks: SELECT queries on the production database, and
Shopify stock levels.

Claude Code may run this file without a permission prompt (a rule in
.claude/settings.local.json allows exactly this command), so it must stay
read-only. Review every change to it.

Why it cannot write:

* Database: each SQL file is screened before it is sent. It must be a single
  statement that starts with SELECT or WITH, and no data-changing or
  session-changing keyword or function may appear outside string literals
  (INSERT, UPDATE, DELETE, SET, INTO, FOR UPDATE, set_config(), nextval(), ...).
  The session is opened with default_transaction_read_only=on, every query runs
  inside SET TRANSACTION READ ONLY, the session is checked to be read-only
  before anything runs, and every transaction is rolled back, never committed.
* Shopify: only the three fixed read queries defined below are ever sent, and
  any query text containing "mutation" is refused before it leaves the machine.

Nothing secret is printed. The database password and the shop domain come from
infra/terraform/terraform.tfvars and the Shopify token from Secret Manager;
every line of output is scrubbed of all three.

Usage, from the repository root:

    py -B -X utf8 scripts/prod_readonly_check.py --sql q.sql [--sql more.sql] [--max-rows 200]
    py -B -X utf8 scripts/prod_readonly_check.py --shopify-sku B45goldbracelet [--shopify-sku ...]
    py -B -X utf8 scripts/prod_readonly_check.py --self-test

The Cloud SQL Auth Proxy binary is the one scripts/run_cli.ps1 downloads into
.local/cloud-sql-proxy/. This script starts its own proxy on port 5439, so it
never collides with a run_cli.ps1 session on 5433.

Exit codes: 0 = done, 1 = a check failed, 2 = refused (bad SQL or usage).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROJECT_ID = "inventory-496204"
CONN_NAME = f"{PROJECT_ID}:asia-northeast1:product-system"
DB_NAME = "product_system"
DB_USER = "postgres"
PROXY_PORT = 5439
PROXY_EXE = REPO / ".local" / "cloud-sql-proxy" / "cloud-sql-proxy.exe"
TFVARS = REPO / "infra" / "terraform" / "terraform.tfvars"
SHOPIFY_API_VERSION = "2025-04"
GCLOUD_PYTHON = Path("C:/Users/Administrator/AppData/Local/Programs/Python/Python312/python.exe")

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2

# --------------------------------------------------------------------------
# SQL screening
# --------------------------------------------------------------------------

# Whole words that have no place in a read-only query. Matched case-insensitively
# outside string literals and comments, so 'updated_at' or a reason text that
# says "update" does not trip them.
_FORBIDDEN_WORDS = (
    "insert",
    "update",
    "delete",
    "merge",
    "upsert",
    "alter",
    "create",
    "drop",
    "truncate",
    "grant",
    "revoke",
    "copy",
    "call",
    "do",
    "set",
    "reset",
    "lock",
    "vacuum",
    "analyze",
    "analyse",
    "refresh",
    "cluster",
    "reindex",
    "comment",
    "prepare",
    "execute",
    "deallocate",
    "listen",
    "unlisten",
    "notify",
    "begin",
    "start",
    "commit",
    "rollback",
    "abort",
    "savepoint",
    "release",
    "discard",
    "import",
    "into",
    "share",
    "checkpoint",
    "load",
    "reassign",
    "security",
)
_FORBIDDEN_WORD_RE = re.compile(r"\b(" + "|".join(_FORBIDDEN_WORDS) + r")\b", re.IGNORECASE)

# Functions with side effects, or that read the server's files, or that would hold
# a connection open. A call is the name followed by "(".
_FORBIDDEN_FUNC_RE = re.compile(
    r"\b(set_config|nextval|setval|currval|lastval|txid_current\w*|pg_current_xact_id\w*"
    r"|pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile"
    r"|pg_sleep\w*|pg_advisory\w*|pg_try_advisory\w*|lo_\w+|dblink\w*"
    r"|pg_read_\w+|pg_ls_\w+|pg_stat_file|pg_file_\w+|pg_switch_wal|pg_promote"
    r"|pg_create_\w+|pg_drop_\w+|pg_replication_\w+|pg_logical_\w+)\s*\(",
    re.IGNORECASE,
)


class Refused(Exception):
    """The SQL was not accepted as a single read-only statement."""


def screen_sql(sql: str) -> str:
    """Return the statement (without a trailing semicolon) if it is a single
    read-only SELECT/WITH statement; raise Refused otherwise."""
    text = sql.replace("\r\n", "\n")
    if "$" in re.sub(r"'(?:[^']|'')*'", "''", text):
        # Dollar quoting ($$ ... $$) is how DO blocks and function bodies are
        # written; a read query never needs it. Positional "$1" placeholders are
        # not used by this script either.
        raise Refused("dollar quoting or $ parameters are not allowed")
    # Remove comments, then string literals. Block comments can nest in
    # PostgreSQL; anything left half-open is refused below.
    text = re.sub(r"--[^\n]*", " ", text)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    if "/*" in text or "*/" in text:
        raise Refused("unbalanced or nested block comment")
    if re.search(r"\bE'", text, re.IGNORECASE):
        raise Refused("E'...' escape strings are not allowed")
    stripped = re.sub(r"'(?:[^']|'')*'", "''", text)
    if "'" in stripped.replace("''", ""):
        raise Refused("unbalanced string literal")
    body = stripped.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    if not body:
        raise Refused("empty statement")
    if ";" in body:
        raise Refused("more than one statement")
    first = body.split(None, 1)[0].lower()
    if first not in ("select", "with"):
        raise Refused(f"must start with SELECT or WITH, not {first!r}")
    m = _FORBIDDEN_WORD_RE.search(body)
    if m:
        raise Refused(f"keyword {m.group(1).upper()!r} is not allowed in a read-only check")
    m = _FORBIDDEN_FUNC_RE.search(body)
    if m:
        raise Refused(f"function {m.group(1)!r} is not allowed in a read-only check")
    # Return the original text minus a trailing semicolon, so literals survive.
    original = sql.strip()
    return original[:-1].rstrip() if original.endswith(";") else original


# --------------------------------------------------------------------------
# Secrets and output
# --------------------------------------------------------------------------

_SECRETS: list[str] = []


def scrub(value: object) -> str:
    s = str(value)
    for secret in _SECRETS:
        if secret:
            s = s.replace(secret, "***")
    return s


def out(line: object = "") -> None:
    print(scrub(line), flush=True)


def tfvar(key: str) -> str:
    text = TFVARS.read_text(encoding="utf-8")
    m = re.search(r"(?m)^\s*" + re.escape(key) + r'\s*=\s*"([^"]+)"', text)
    return m.group(1).strip() if m else ""


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------


def _wait_for_port(port: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.5)
    return False


def run_sql_files(paths: list[Path], max_rows: int, max_width: int) -> int:
    statements: list[tuple[Path, str]] = []
    for path in paths:
        if not path.is_file():
            out(f"refused: {path} is not a file")
            return EXIT_REFUSED
        try:
            statements.append((path, screen_sql(path.read_text(encoding="utf-8-sig"))))
        except Refused as ex:
            out(f"refused: {path.name}: {ex}")
            return EXIT_REFUSED

    password = tfvar("db_password")
    if not password:
        out("failed: db_password not found in terraform.tfvars")
        return EXIT_FAILED
    _SECRETS.append(password)
    if not PROXY_EXE.is_file():
        out(f"failed: {PROXY_EXE} is missing; run scripts/run_cli.ps1 once to download it")
        return EXIT_FAILED

    import psycopg2  # local import: --self-test must work without a database driver

    # Fixed arguments only: the proxy binary, the instance name and the port.
    proxy = subprocess.Popen(  # noqa: S603
        [str(PROXY_EXE), CONN_NAME, f"--port={PROXY_PORT}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not _wait_for_port(PROXY_PORT, 30):
            out("failed: the Cloud SQL Auth Proxy did not start")
            return EXIT_FAILED
        time.sleep(1.0)
        conn = psycopg2.connect(
            host="127.0.0.1",
            port=PROXY_PORT,
            dbname=DB_NAME,
            user=DB_USER,
            password=password,
            connect_timeout=20,
            options=(
                "-c default_transaction_read_only=on -c statement_timeout=60000"
                " -c lock_timeout=5000 -c idle_in_transaction_session_timeout=60000"
            ),
        )
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor() as cur:
                cur.execute("SHOW transaction_read_only")
                row = cur.fetchone()
                if not row or row[0] != "on":
                    out("failed: the session is not read-only; nothing was run")
                    return EXIT_FAILED
            conn.rollback()
            out("session: read-only (verified)")
            for path, statement in statements:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(statement)
                    cols = [d[0] for d in (cur.description or [])]
                    rows = cur.fetchmany(max_rows + 1)
                conn.rollback()
                out(f"\n== {path.name}")
                out("\t".join(cols))
                for r in rows[:max_rows]:
                    cells = ["NULL" if v is None else str(v) for v in r]
                    cells = [
                        c if len(c) <= max_width else c[: max_width - 3] + "..." for c in cells
                    ]
                    out("\t".join(cells))
                more = " (more rows not shown)" if len(rows) > max_rows else ""
                out(f"-- {min(len(rows), max_rows)} row(s){more}")
        finally:
            conn.rollback()
            conn.close()
    except Exception as ex:  # report without leaking connection details
        out(f"failed: {type(ex).__name__}: {ex}")
        return EXIT_FAILED
    finally:
        proxy.terminate()
        try:
            proxy.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proxy.kill()
    return EXIT_OK


# --------------------------------------------------------------------------
# Shopify
# --------------------------------------------------------------------------

_Q_LOCATION = 'query { locations(first: 1, query: "status:active") { edges { node { id } } } }'
_Q_ITEM = "query($q: String!) { inventoryItems(first: 2, query: $q) { edges { node { id sku } } } }"
_Q_LEVEL = (
    "query($itemId: ID!, $locId: ID!) { inventoryItem(id: $itemId) {"
    " inventoryLevel(locationId: $locId) {"
    ' quantities(names: ["on_hand", "available", "committed"]) { name quantity } } } }'
)


def run_shopify(skus: list[str]) -> int:
    import httpx

    shop = tfvar("shopify_shop_domain")
    if not shop:
        out("failed: shopify_shop_domain not found in terraform.tfvars")
        return EXIT_FAILED
    _SECRETS.append(shop)
    env = dict(os.environ)
    if GCLOUD_PYTHON.is_file():
        env["CLOUDSDK_PYTHON"] = str(GCLOUD_PYTHON)
    gcloud = shutil.which("gcloud.cmd") or shutil.which("gcloud")
    if not gcloud:
        out("failed: gcloud is not on PATH")
        return EXIT_FAILED
    # Fixed arguments only; no shell.
    res = subprocess.run(  # noqa: S603
        [
            gcloud,
            "secrets",
            "versions",
            "access",
            "latest",
            "--secret=shopify-access-token",
            f"--project={PROJECT_ID}",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    token = (res.stdout or "").strip()  # Windows-sourced secrets carry a trailing CR
    if not token:
        out("failed: could not read the Shopify token from Secret Manager")
        return EXIT_FAILED
    _SECRETS.append(token)
    endpoint = f"https://{shop}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"

    def gql(client: httpx.Client, query: str, variables: dict[str, str]) -> dict:
        if "mutation" in query.lower():
            raise RuntimeError("refusing to send a mutation")
        resp = client.post(
            endpoint,
            json={"query": query, "variables": variables},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"GraphQL errors: {body['errors']}")
        return body.get("data") or {}

    status = EXIT_OK
    try:
        with httpx.Client(timeout=30.0) as client:
            edges = (gql(client, _Q_LOCATION, {}).get("locations") or {}).get("edges") or []
            if not edges:
                out("failed: no active Shopify location")
                return EXIT_FAILED
            loc = edges[0]["node"]["id"]
            for sku in skus:
                safe = sku.replace('"', '\\"')
                found = gql(client, _Q_ITEM, {"q": f'sku:"{safe}"'}).get("inventoryItems") or {}
                items = found.get("edges") or []
                if len(items) != 1:
                    why = "not found" if not items else f"ambiguous ({len(items)} items)"
                    out(f"{sku}\t{why}")
                    status = EXIT_FAILED
                    continue
                item_id = items[0]["node"]["id"]
                data = gql(client, _Q_LEVEL, {"itemId": item_id, "locId": loc})
                level = (data.get("inventoryItem") or {}).get("inventoryLevel") or {}
                qty = {q["name"]: q["quantity"] for q in level.get("quantities") or []}
                out(
                    f"{sku}\ton_hand={qty.get('on_hand')}\tavailable={qty.get('available')}"
                    f"\tcommitted={qty.get('committed')}"
                )
    except Exception as ex:
        out(f"failed: {type(ex).__name__}: {ex}")
        return EXIT_FAILED
    return status


# --------------------------------------------------------------------------
# Self-test (no network, no database)
# --------------------------------------------------------------------------

_ACCEPT = [
    "SELECT 1",
    "select now();",
    "WITH a AS (SELECT 1 AS x) SELECT x FROM a;",
    "SELECT 'insert into t; update' AS literal_is_fine",
    "-- update t set x = 1\nSELECT 2",
    "SELECT updated_at, created_at, started_at FROM sync_attempts OFFSET 5 LIMIT 3",
    "SELECT reason FROM inventory_events WHERE reason LIKE '%update%'",
    "SELECT 'it''s fine'",
]
_REJECT = [
    "UPDATE t SET x = 1",
    "SELECT 1; DELETE FROM t",
    "SELECT set_config('default_transaction_read_only', 'off', false)",
    "SELECT * INTO new_table FROM t",
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t FOR SHARE",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
    "SELECT pg_terminate_backend(1)",
    "DO $$ BEGIN END $$",
    "SELECT 1 /* never closed",
    "SET default_transaction_read_only = off",
    "SELECT nextval('s')",
    "COPY t TO STDOUT",
    "BEGIN",
    "",
    "SELECT 'unbalanced",
    "EXPLAIN ANALYZE SELECT 1",
    "SELECT E'\\x27; DROP TABLE t; --'",
    "SELECT pg_sleep(100)",
    "SELECT lo_import('/etc/passwd')",
    "SELECT pg_read_file('postgresql.conf')",
    "CALL p()",
    "TRUNCATE t",
]


def self_test() -> int:
    bad = 0
    for sql in _ACCEPT:
        try:
            screen_sql(sql)
        except Refused as ex:
            bad += 1
            out(f"FAIL (should accept): {sql!r}: {ex}")
    for sql in _REJECT:
        try:
            screen_sql(sql)
            bad += 1
            out(f"FAIL (should refuse): {sql!r}")
        except Refused:
            pass
    for q in (_Q_LOCATION, _Q_ITEM, _Q_LEVEL):
        if "mutation" in q.lower():
            bad += 1
            out("FAIL: a Shopify query contains 'mutation'")
    out(f"self-test: {len(_ACCEPT)} accepted cases, {len(_REJECT)} refused cases, {bad} failure(s)")
    return EXIT_OK if bad == 0 else EXIT_FAILED


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    parser = argparse.ArgumentParser(
        description="Read-only production checks (database SELECTs, Shopify stock)."
    )
    parser.add_argument(
        "--sql", action="append", default=[], type=Path, help="file with one SELECT/WITH statement"
    )
    parser.add_argument(
        "--shopify-sku", action="append", default=[], help="Shopify SKU to read stock levels for"
    )
    parser.add_argument("--max-rows", type=int, default=200)
    parser.add_argument("--max-width", type=int, default=300, help="truncate longer cell values")
    parser.add_argument(
        "--self-test", action="store_true", help="check the SQL screening; touches nothing"
    )
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.sql and not args.shopify_sku:
        parser.print_usage()
        return EXIT_REFUSED
    status = EXIT_OK
    if args.sql:
        max_rows, max_width = max(1, args.max_rows), max(20, args.max_width)
        status = max(status, run_sql_files(args.sql, max_rows, max_width))
        if status == EXIT_REFUSED:
            return status
    if args.shopify_sku:
        out("")
        status = max(status, run_shopify(args.shopify_sku))
    return status


if __name__ == "__main__":
    sys.exit(main())
