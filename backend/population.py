"""Derive the population (the action_taken codes) a validated query covers, or refuse to.

The check is deliberately narrow and fails closed. It runs on the qualified parse tree from
SqlGuard.validate, after the guard has accepted the query. A query's population comes only from
these filters:

- For every reference to applications (a table in a SELECT's FROM/JOIN, not a CTE name), the
  population is read from that SELECT's own WHERE: its top-level AND parts of the form
  <that table>.action_taken = <integer> or IN (<integers>), with codes 1-8. No such part means
  all records; two or more mean the population is unverified.
- action_taken may also appear, without filtering anything, as a plain column in SELECT,
  GROUP BY or ORDER BY, and in a join whose whole ON clause is
  action_taken_labels.code = <x>.action_taken. Columns that a CTE or subquery passes up from
  action_taken (under any alias) follow the same rules, and may not be filtered.
- Any other use of action_taken (OR, NOT, CASE, FILTER, HAVING, other ON conditions, comparisons
  in SELECT, outer filters over CTEs, subqueries) makes the population unverified. An action_taken
  condition somewhere in the query is never taken as the population by itself.
- Every reference to applications must have the same population. denial_reasons must be joined
  to applications in the same SELECT, on row_id. A query that reads only label tables has
  population "none".
"""
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

RECORDS_TABLE = "applications"
REASONS_TABLE = "denial_reasons"
OUTCOME_COLUMN = "action_taken"
OUTCOME_LABELS_TABLE = "action_taken_labels"
VALID_CODES = frozenset(range(1, 9))


@dataclass(frozen=True)
class Population:
    scope: str          # "codes", "all" or "none"
    codes: tuple = ()   # sorted action_taken codes when scope == "codes"

    def describe(self):
        return f"action_taken {list(self.codes)}" if self.scope == "codes" else self.scope


ALL = Population("all")
NONE = Population("none")


class PopulationError(Exception):
    """category is population_unverified or population_mismatch; message is safe to show."""

    def __init__(self, category, message):
        super().__init__(f"{category}: {message}")
        self.category = category
        self.message = message


def _unverified(message):
    return PopulationError("population_unverified", message)


def _source(scope, column):
    """The Table or Scope a qualified column refers to, looking outwards for correlated columns."""
    while scope is not None:
        if column.table in scope.sources:
            return scope.sources[column.table]
        scope = scope.parent
    return None


class _Analysis:
    def __init__(self):
        self._outputs = {}

    def output_flags(self, scope):
        """[(output name, derived from action_taken)] for a SELECT or set-operation scope."""
        key = id(scope.expression)
        if key not in self._outputs:
            if isinstance(scope.expression, exp.Select):
                flags = [
                    (projection.alias_or_name,
                     any(self.is_outcome(scope, column) for column in projection.find_all(exp.Column)))
                    for projection in scope.expression.expressions
                ]
            else:  # UNION / INTERSECT / EXCEPT: outputs are positional, named by the left side
                left, right = (self.output_flags(s) for s in scope.set_operation_scopes)
                flags = [(name, l_flag or r_flag) for (name, l_flag), (_, r_flag) in zip(left, right)]
            self._outputs[key] = flags
        return self._outputs[key]

    def is_outcome(self, scope, column):
        """True if the column is applications.action_taken, any action_taken_labels column (filtering
        those filters the outcome too), or a column passed up from one of them."""
        source = _source(scope, column)
        if isinstance(source, exp.Table):
            if source.name.lower() == OUTCOME_LABELS_TABLE:
                return True
            return source.name.lower() == RECORDS_TABLE and column.name.lower() == OUTCOME_COLUMN
        if isinstance(source, Scope):
            return any(name == column.name and flag for name, flag in self.output_flags(source))
        if not column.table and not isinstance(scope.expression, exp.Select):
            # An unqualified column at set-operation level (e.g. ORDER BY over a UNION).
            return any(name == column.name and flag for name, flag in self.output_flags(scope))
        # Unresolvable: fail closed if it could be the outcome column.
        return column.name.lower() == OUTCOME_COLUMN


def _conjuncts(condition):
    condition = condition.unnest()
    if isinstance(condition, exp.And):
        yield from _conjuncts(condition.left)
        yield from _conjuncts(condition.right)
    else:
        yield condition


def _integer(node):
    if isinstance(node, exp.Literal) and not node.is_string and node.this.isdigit():
        return int(node.this)
    return None


def _filter_codes(part, scope, record_aliases):
    """(alias, column, codes) if this WHERE part is a supported population filter, else None."""
    if isinstance(part, exp.EQ):
        column, value = part.left, part.right
        if not isinstance(column, exp.Column):
            column, value = value, column
        codes = [_integer(value)]
    elif isinstance(part, exp.In) and not part.args.get("query") and not part.args.get("unnest"):
        column, values = part.this, part.expressions
        codes = [_integer(v) for v in values] if values else [None]
    else:
        return None
    if not isinstance(column, exp.Column) or column.name.lower() != OUTCOME_COLUMN:
        return None
    if column.table not in record_aliases or not isinstance(scope.sources.get(column.table), exp.Table):
        return None   # e.g. a column passed up from a CTE: never a population filter
    if None in codes:
        raise _unverified(f"action_taken must be compared with literal integer codes: {part.sql('duckdb')}")
    invalid = sorted(set(codes) - VALID_CODES)
    if invalid:
        raise _unverified(f"action_taken codes must be 1-8, got {invalid}")
    return column.table, column, tuple(sorted(set(codes)))


def _is_label_code(scope, column):
    source = _source(scope, column)
    return (isinstance(source, exp.Table) and source.name.lower() == OUTCOME_LABELS_TABLE
            and column.name.lower() == "code")


def _is_label_join(analysis, scope, column):
    """True if column is one side of a whole ON clause action_taken_labels.code = <outcome column>."""
    condition = column.parent
    if not (isinstance(condition, exp.EQ) and isinstance(condition.parent, exp.Join)
            and condition.arg_key == "on"):
        return False
    left, right = condition.left, condition.right
    if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
        return False
    for code, outcome in ((left, right), (right, left)):
        outcome_source = _source(scope, outcome)
        from_labels_table = (isinstance(outcome_source, exp.Table)
                             and outcome_source.name.lower() == OUTCOME_LABELS_TABLE)
        if _is_label_code(scope, code) and not from_labels_table and analysis.is_outcome(scope, outcome):
            return True
    return False


def _allowed_position(analysis, scope, column):
    parent = column.parent
    if isinstance(parent, exp.Alias) and parent.parent is scope.expression and parent.arg_key == "expressions":
        return True
    if parent is scope.expression and column.arg_key == "expressions":
        return True
    if isinstance(parent, exp.Group):
        return True
    if isinstance(parent, exp.Ordered) and isinstance(parent.parent, exp.Order):
        return True
    return _is_label_join(analysis, scope, column)


def _check_reasons_join(select, scope, reason_aliases, record_aliases):
    joined = set()
    for join in select.args.get("joins") or []:
        condition = join.args.get("on")
        if not isinstance(condition, exp.EQ):
            continue
        left, right = condition.left, condition.right
        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
            continue
        if left.name.lower() != "row_id" or right.name.lower() != "row_id":
            continue
        pair = {left.table, right.table}
        reasons = pair & reason_aliases
        if reasons and pair & record_aliases:
            joined |= reasons
    missing = reason_aliases - joined
    if missing:
        raise _unverified("denial_reasons must be joined to applications on row_id in the same SELECT")


def derive_population(tree):
    """Return the Population of a qualified query tree, or raise PopulationError."""
    analysis = _Analysis()
    populations = []

    for scope in traverse_scope(tree):
        select = scope.expression
        filter_columns = set()

        if isinstance(select, exp.Select):
            tables = {alias: source for alias, (_, source) in scope.selected_sources.items()
                      if isinstance(source, exp.Table)}
            record_aliases = {a for a, t in tables.items() if t.name.lower() == RECORDS_TABLE}
            reason_aliases = {a for a, t in tables.items() if t.name.lower() == REASONS_TABLE}

            codes_by_alias = {}
            where = select.args.get("where")
            if where is not None:
                for part in _conjuncts(where.this):
                    found = _filter_codes(part, scope, record_aliases)
                    if found is None:
                        continue
                    alias, column, codes = found
                    if alias in codes_by_alias:
                        raise _unverified(f"more than one action_taken filter on {alias}")
                    codes_by_alias[alias] = codes
                    filter_columns.add(id(column))
            for alias in sorted(record_aliases):
                codes = codes_by_alias.get(alias)
                populations.append(Population("codes", codes) if codes else ALL)

            if reason_aliases:
                _check_reasons_join(select, scope, reason_aliases, record_aliases)

        for column in scope.columns:
            if id(column) in filter_columns or not analysis.is_outcome(scope, column):
                continue
            if not _allowed_position(analysis, scope, column):
                context = column.parent.sql("duckdb") if column.parent else column.sql("duckdb")
                raise _unverified(f"action_taken is used where the population cannot be verified: {context}")

    distinct = set(populations)
    if not distinct:
        return NONE
    if len(distinct) > 1:
        found = ", ".join(sorted(p.describe() for p in distinct))
        raise _unverified(f"the query reads applications with different populations ({found})")
    return distinct.pop()


def check_declared(declared, derived):
    """Raise population_mismatch unless the model's declared population equals the derived one."""
    if declared != derived:
        raise PopulationError(
            "population_mismatch",
            f"the reply declares {declared.describe()}, but the SQL filters {derived.describe()}",
        )
