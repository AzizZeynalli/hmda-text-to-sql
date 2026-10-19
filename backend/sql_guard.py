"""Validate and run one generated SQL query against the HMDA DuckDB database.

Two complementary layers. Each covers gaps in the other, and together they reduce the risk from
generated SQL, but neither is a guarantee against every dangerous query:

1. The database connection (open_query_connection): read-only, no file/network access, no
   extension loading, locked configuration, and memory, thread and temporary-disk settings as
   resource controls.
   The database file contains only the approved tables (scripts/build_db.py verifies this, and
   SqlGuard checks it again).
2. The validator (SqlGuard.validate): exactly one SELECT query; only approved tables, referenced
   by plain name (a CTE name counts only where it is in scope); no table functions; only functions
   on an explicit allowlist (anything not listed is rejected - a function is not assumed harmless
   just because it is not known to be dangerous); every column must exist. Anything the validator
   cannot parse is rejected.

Limits of the resource controls (see docs/sql-guard.md for detail):
- The timeout interrupts DuckDB cooperatively; it is enforced at DuckDB's interrupt checkpoints,
  so a query can run slightly past it, and it does not cover Python-side work after fetching.
- memory_limit and threads are DuckDB resource controls, not hard process limits. They apply to
  the DuckDB database instance, which DuckDB shares between connections to the same file in one
  process, so concurrent queries share them, and not every allocation is tracked.
- A query that exceeds memory_limit can spill to a temporary directory next to the database
  (<db>.tmp). Disabling external access blocks files a query names, not DuckDB's own internal
  temporary files, so spilling still happens. max_temp_directory_size (default 1GB) is set, but
  its enforcement is unverified: in one experiment with DuckDB 1.5.6 a sort spilled well past it
  (reproduce with scripts/repro_temp_dir_limit.py). The timeout does not cap disk usage either;
  it limits run time, not how much a query writes.
- The row limit caps rows *returned*, not rows computed: a query still computes its full result
  (bounded only by the timeout and the resource controls) before rows are fetched. Columns and
  cell sizes are not capped.
- Allowed functions, joins and recursive CTEs can still be expensive; only the timeout and the
  resource controls bound that.
- The validator checks the query with sqlglot, but DuckDB executes the original text. If the two
  parsers ever disagree, layer 1 still applies, but it does not block everything the validator does.
- The guard does not limit how many queries run at once; backend/api.py does (per process).
"""
import re
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

APPROVED_TABLES = frozenset({
    "applications",
    "denial_reasons",
    "loan_type_labels",
    "action_taken_labels",
    "denial_reason_labels",
})

# Functions as sqlglot names them (e.g. quantile_cont -> PERCENTILE_CONT). Extend deliberately.
ALLOWED_FUNCTIONS = frozenset({
    # aggregates
    "COUNT", "SUM", "AVG", "MIN", "MAX", "MEDIAN", "PERCENTILE_CONT", "PERCENTILE_DISC", "MODE",
    "STDDEV", "STDDEV_SAMP", "STDDEV_POP", "VARIANCE", "VARIANCE_POP",
    # window functions
    "ROW_NUMBER", "RANK", "DENSE_RANK", "PERCENT_RANK", "CUME_DIST", "NTILE", "LAG", "LEAD",
    # boolean operators: sqlglot models AND/OR as functions, so they must be listed here.
    # Population rules (where action_taken filters may appear) are a separate pipeline check.
    "AND", "OR",
    # conditionals, casts and arithmetic
    "CASE", "IF", "COALESCE", "NULLIF", "CAST", "TRY_CAST", "ROUND", "ABS", "FLOOR", "CEIL",
    "GREATEST", "LEAST",
    # text
    "LOWER", "UPPER", "LENGTH", "TRIM", "CONCAT",
})


@dataclass(frozen=True)
class Limits:
    timeout_seconds: float = 5.0
    max_rows: int = 1000
    memory_limit: str = "1GB"
    threads: int = 4
    max_temp_directory_size: str = "1GB"


class GuardError(Exception):
    """A rejected or failed query. category is stable and machine-readable; message is safe to show."""

    def __init__(self, category, message):
        super().__init__(f"{category}: {message}")
        self.category = category
        self.message = message


@dataclass(frozen=True)
class ValidatedQuery:
    sql: str                 # the original text; this is what runs
    tree: exp.Expression     # qualified parse tree, for later checks (e.g. SQL-derived caveats)
    tables: frozenset


@dataclass(frozen=True)
class QueryResult:
    columns: list
    rows: list
    truncated: bool          # True when the query produced more than row_limit rows
    row_limit: int
    elapsed_seconds: float


def open_query_connection(db_path, limits=Limits()):
    """Read-only connection with file/network access, extension loading and config changes off."""
    return duckdb.connect(
        str(db_path),
        read_only=True,
        config={
            "enable_external_access": False,
            "autoload_known_extensions": False,
            "autoinstall_known_extensions": False,
            "allow_community_extensions": False,
            "memory_limit": limits.memory_limit,
            "threads": limits.threads,
            # Limit for DuckDB's own temporary (spill) files, which external access settings do not
            # block. Applied, but enforcement is unverified (see docs/sql-guard.md and
            # scripts/repro_temp_dir_limit.py).
            "max_temp_directory_size": limits.max_temp_directory_size,
            # Must come last: after this, no setting can be changed on this database instance.
            "lock_configuration": True,
        },
    )


_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){2,}")


def _safe_message(error):
    """First line of a DuckDB error, with filesystem paths removed."""
    first_line = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
    return _PATH.sub("<path>", first_line)


def _function_name(node):
    return node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name()


def _visible_cte_names(table):
    """CTE names that a table reference at this point in the query can refer to.

    Walking up from the reference: a query's WITH list is visible inside that query's body; inside
    one CTE's definition, only the CTEs defined before it are visible (and itself, if RECURSIVE).
    CTEs defined in other subqueries, or later in the same WITH list, are not visible.
    """
    visible = set()
    child, parent = table, table.parent
    while parent is not None:
        if isinstance(parent, exp.With):
            # child is the CTE whose definition contains the reference.
            ctes = parent.expressions
            position = next(i for i, cte in enumerate(ctes) if cte is child)
            visible.update(cte.alias_or_name.lower() for cte in ctes[:position])
            if parent.args.get("recursive"):
                visible.add(child.alias_or_name.lower())
            # Skip the query that owns this WITH list; its CTEs were handled above.
            child = parent.parent
            parent = child.parent
            continue
        with_ = parent.args.get("with_")
        if with_ is not None and child is not with_:
            visible.update(cte.alias_or_name.lower() for cte in with_.expressions)
        child, parent = parent, parent.parent
    return visible


class SqlGuard:
    def __init__(self, db_path, limits=Limits()):
        self.db_path = Path(db_path)
        self.limits = limits
        with closing(self.connect()) as con:
            tables = {name for (name,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
            views = {name for (name,) in con.execute(
                "SELECT view_name FROM duckdb_views() WHERE NOT internal").fetchall()}
            if tables | views != APPROVED_TABLES:
                raise GuardError(
                    "database_mismatch",
                    f"database must contain exactly {sorted(APPROVED_TABLES)}, found {sorted(tables | views)}; "
                    "rebuild it with scripts/build_db.py",
                )
            self.schema = {
                table: dict(con.execute(
                    "SELECT column_name, data_type FROM duckdb_columns() "
                    "WHERE table_name = ? ORDER BY column_index", [table]).fetchall())
                for table in sorted(APPROVED_TABLES)
            }

    def connect(self):
        return open_query_connection(self.db_path, self.limits)

    def validate(self, sql):
        if not isinstance(sql, str) or not sql.strip():
            raise GuardError("empty", "no SQL was provided")

        # sqlglot first: it only parses, never touches the database or files.
        try:
            statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
        except ParseError as error:
            raise GuardError("parse_error", f"could not parse the SQL: {str(error).splitlines()[0]}")
        if not statements:
            raise GuardError("empty", "no SQL statement was found")
        if len(statements) > 1:
            raise GuardError("multiple_statements", "exactly one statement is allowed")
        tree = statements[0]
        if not isinstance(tree, exp.Query):
            raise GuardError("not_select", "only a single SELECT query is allowed")

        # DuckDB's own parser must agree there is exactly one SELECT. Run it on the restricted
        # connection: parsing some statements (e.g. IMPORT DATABASE) makes DuckDB read files.
        try:
            with closing(self.connect()) as con:
                duck_statements = con.extract_statements(sql)
        except duckdb.Error as error:
            raise GuardError("parse_error", f"DuckDB could not parse the SQL: {_safe_message(error)}")
        if len(duck_statements) != 1:
            raise GuardError("multiple_statements", "exactly one statement is allowed")
        if duck_statements[0].type != duckdb.StatementType.SELECT:
            raise GuardError("not_select", "only a single SELECT query is allowed")

        tables = set()
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier):
                raise GuardError("table_function", f"table functions are not allowed: {table.this.sql('duckdb')}")
            if table.args.get("db") or table.args.get("catalog"):
                raise GuardError("qualified_name", f"refer to tables by plain name only: {table.sql('duckdb')}")
            name = table.name.lower()
            if name in _visible_cte_names(table):
                continue
            if name not in APPROVED_TABLES:
                raise GuardError(
                    "table_not_allowed",
                    f"table {table.name!r} is not available; use one of {sorted(APPROVED_TABLES)}",
                )
            tables.add(name)
        if any(True for _ in tree.find_all(exp.Lateral)):
            raise GuardError("table_function", "LATERAL is not allowed")

        for node in tree.find_all(exp.Func):
            name = _function_name(node)
            if name not in ALLOWED_FUNCTIONS:
                raise GuardError("function_not_allowed", f"function {name} is not allowed")

        try:
            qualified = qualify(tree.copy(), schema=self.schema, dialect="duckdb",
                                validate_qualify_columns=True, quote_identifiers=False)
        except OptimizeError as error:
            raise GuardError("unknown_column", str(error).split(". Line:")[0])
        except Exception as error:  # fail closed if sqlglot cannot analyse the query
            raise GuardError("parse_error", f"could not check the query's columns: {type(error).__name__}")

        return ValidatedQuery(sql=sql, tree=qualified, tables=frozenset(tables))

    def run(self, query):
        if not isinstance(query, ValidatedQuery):
            raise TypeError("run() only accepts a ValidatedQuery from validate()")

        con = self.connect()

        def interrupt():
            try:
                con.interrupt()
            except duckdb.Error:
                pass

        timer = threading.Timer(self.limits.timeout_seconds, interrupt)
        start = time.monotonic()
        timer.start()
        try:
            cursor = con.execute(query.sql)
            columns = [d[0] for d in cursor.description]
            # One extra row tells us whether the result was cut off.
            rows = cursor.fetchmany(self.limits.max_rows + 1)
        except duckdb.InterruptException:
            raise GuardError("timeout", f"the query exceeded the {self.limits.timeout_seconds:g}-second limit")
        except duckdb.Error as error:
            raise GuardError("execution_error", _safe_message(error))
        finally:
            timer.cancel()
            con.close()

        truncated = len(rows) > self.limits.max_rows
        return QueryResult(
            columns=columns,
            rows=rows[: self.limits.max_rows],
            truncated=truncated,
            row_limit=self.limits.max_rows,
            elapsed_seconds=time.monotonic() - start,
        )

    def validate_and_run(self, sql):
        return self.run(self.validate(sql))
