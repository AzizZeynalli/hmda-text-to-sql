"""Check that a summary's metric columns hold what their names say, using the qualified SQL tree.

A familiar column name alone does not authorize a summary. Before the count or loan-amount summary
is written, every metric column it reads must be exactly one of these direct aggregates, as the
whole SELECT expression under that name:

- record_count, application_count: COUNT(*), COUNT(applications.row_id) or
  COUNT(DISTINCT applications.row_id)
- mean_loan_amount: AVG(applications.loan_amount)
- median_loan_amount: MEDIAN(applications.loan_amount)

Table aliases are resolved to the tables they name, so an alias's text never matters. Anything
around or inside the aggregate (ROUND, CAST, arithmetic, FILTER, OVER, DISTINCT other than on
row_id) makes it unsupported.

Only one query shape is supported: a single SELECT with no CTE, subquery or set operation, that
reads applications in FROM, optionally with plain label joins ([INNER | LEFT [OUTER]] JOIN
loan_type_labels ON loan_type_labels.code = applications.loan_type, and the same for
action_taken_labels and action_taken). This is not general lineage analysis: any other shape is
unsupported, even when it would give the right numbers.

check_metric_columns raises ValueError for anything unsupported; the pipeline then keeps the rows
with its usual fallback note. It checks metric expressions only. It does not check group labels,
filters, or whether the SQL answers the question. The denial summary is not checked yet: its
UNION ALL shape is outside the supported shapes.
"""
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

RECORDS_TABLE = "applications"
# Label table -> the applications column whose codes it labels.
LABEL_JOINS = {"loan_type_labels": "loan_type", "action_taken_labels": "action_taken"}
PLAIN_JOIN_TYPES = {("", ""), ("", "INNER"), ("LEFT", ""), ("LEFT", "OUTER")}

COUNT_FORMS = "COUNT(*), COUNT(applications.row_id) or COUNT(DISTINCT applications.row_id)"
SUPPORTED = {
    "record_count": COUNT_FORMS,
    "application_count": COUNT_FORMS,
    "mean_loan_amount": "AVG(applications.loan_amount)",
    "median_loan_amount": "MEDIAN(applications.loan_amount)",
}


def _used_args(node):
    return {key for key, value in node.args.items() if value}


def _records_column(node, sources, name):
    """True if node is the applications column name, whatever alias the query gave the table."""
    if not isinstance(node, exp.Column) or node.name.lower() != name:
        return False
    source = sources.get(node.table)
    return isinstance(source, exp.Table) and source.name.lower() == RECORDS_TABLE


def _is_count(node, sources):
    # big_int is set on every DuckDB COUNT (it returns BIGINT); it is not part of the expression.
    if type(node) is not exp.Count or _used_args(node) - {"big_int"} != {"this"}:
        return False
    target = node.this
    if isinstance(target, exp.Star):
        return not _used_args(target)
    if isinstance(target, exp.Distinct):
        if _used_args(target) != {"expressions"} or len(target.expressions) != 1:
            return False
        target = target.expressions[0]
    return _records_column(target, sources, "row_id")


def _is_loan_amount(kind, node, sources):
    return type(node) is kind and _used_args(node) == {"this"} and _records_column(node.this, sources, "loan_amount")


def _matches(name, node, sources):
    if name == "mean_loan_amount":
        return _is_loan_amount(exp.Avg, node, sources)
    if name == "median_loan_amount":
        return _is_loan_amount(exp.Median, node, sources)
    return _is_count(node, sources)


def _is_plain_label_join(join, records):
    """True for a join of a label table on <label>.code = <applications>.<the column it labels>."""
    table = join.this
    column = LABEL_JOINS.get(table.name.lower()) if isinstance(table, exp.Table) else None
    if column is None or _used_args(join) - {"this", "on", "side", "kind"}:
        return False
    if ((join.side or "").upper(), (join.kind or "").upper()) not in PLAIN_JOIN_TYPES:
        return False
    on = join.args.get("on")
    if not isinstance(on, exp.EQ) or not all(isinstance(side, exp.Column) for side in (on.left, on.right)):
        return False
    pair = {(side.table, side.name.lower()) for side in (on.left, on.right)}
    return pair == {(table.alias_or_name, "code"), (records, column)}


def _sources(tree):
    """{alias: Table} for the supported query shape, or raise ValueError."""
    if not isinstance(tree, exp.Select):
        raise ValueError("The summary needs a single SELECT, not a set operation such as UNION.")
    if tree.args.get("with_") or len(traverse_scope(tree)) != 1:
        raise ValueError("The summary needs a single SELECT without CTEs or subqueries.")
    from_ = tree.args.get("from_")
    records = from_.this if from_ is not None else None
    if not (isinstance(records, exp.Table) and records.name.lower() == RECORDS_TABLE):
        raise ValueError("The summary needs a query that reads applications in FROM.")
    sources = {records.alias_or_name: records}
    for join in tree.args.get("joins") or []:
        if not _is_plain_label_join(join, records.alias_or_name):
            raise ValueError(f"The summary supports only plain label joins, not: {join.sql('duckdb').strip()}")
        sources[join.this.alias_or_name] = join.this
    return sources


def check_metric_columns(tree, names):
    """Raise ValueError unless each named output column is its supported direct aggregate.

    tree is the qualified tree from SqlGuard.validate; names are the metric columns the summary
    will read from the result.
    """
    names = set(names)
    if not names:
        return
    sources = _sources(tree)
    seen = set()
    for projection in tree.expressions:
        name = projection.alias_or_name
        if name not in names:
            continue
        if name in seen:
            raise ValueError(f"The query returns more than one {name} column.")
        seen.add(name)
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if not _matches(name, node, sources):
            raise ValueError(f"{name} must be {SUPPORTED[name]}, but the query computes it as "
                             f"{node.sql('duckdb')}.")
    missing = sorted(names - seen)
    if missing:
        raise ValueError(f"{', '.join(missing)} could not be traced to the query's SELECT list.")
