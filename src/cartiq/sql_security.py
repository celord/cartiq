"""Conservative SQL validation for the owner-scoped read-only escape hatch.

The role and RLS are the data boundary; this validator also prevents SELECT
functions from changing the role, owner context or timeout during the query.
Only explicitly safe built-in functions are callable.
"""

from pglast import ast, parse_sql
from pglast.stream import RawStream
from pglast.visitors import Visitor

SAFE_FUNCTIONS = {
    "abs",
    "avg",
    "count",
    "date_trunc",
    "generate_series",
    "greatest",
    "least",
    "length",
    "lower",
    "max",
    "min",
    "pg_sleep",
    "round",
    "substring",
    "sum",
    "trim",
    "upper",
}
SAFE_TYPES = {
    "bool",
    "boolean",
    "date",
    "float4",
    "float8",
    "int2",
    "int4",
    "int8",
    "interval",
    "numeric",
    "text",
    "time",
    "timestamp",
    "timestamptz",
    "varchar",
}


class SelectValidator(Visitor):
    def __init__(self, cte_names):
        self.cte_names = cte_names

    def visit_SelectStmt(self, ancestors, node):
        if node.intoClause or node.lockingClause:
            raise ValueError("SELECT INTO and row locks are not allowed")

    def visit_CommonTableExpr(self, ancestors, node):
        if not isinstance(node.ctequery, ast.SelectStmt):
            raise TypeError("only SELECT common table expressions are allowed")

    def visit_FuncCall(self, ancestors, node):
        names = [name.sval for name in node.funcname]
        if (
            not (len(names) == 1 or len(names) == 2 and names[0] == "pg_catalog")
            or names[-1] not in SAFE_FUNCTIONS
        ):
            raise ValueError("function is not permitted")
        node.funcname = (ast.String(sval="pg_catalog"), ast.String(sval=names[-1]))

    def visit_TypeCast(self, ancestors, node):
        names = [name.sval for name in node.typeName.names]
        if (
            not (len(names) == 1 or len(names) == 2 and names[0] == "pg_catalog")
            or names[-1] not in SAFE_TYPES
        ):
            raise ValueError("type is not permitted")

    def visit_A_Expr(self, ancestors, node):
        if node.name and len(node.name) != 1:
            raise ValueError("schema-qualified operators are not allowed")

    def visit_RangeVar(self, ancestors, node):
        if node.schemaname not in (None, "public") or node.relname.startswith("pg_"):
            raise ValueError("system and external schemas are not allowed")
        if node.schemaname is None and node.relname not in self.cte_names:
            node.schemaname = "public"


class CommonTableNames(Visitor):
    def __init__(self):
        self.names = set()

    def visit_CommonTableExpr(self, ancestors, node):
        self.names.add(node.ctename)


def validate_select(query: str) -> str:
    statements = parse_sql(query)
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.SelectStmt):
        raise ValueError("exactly one SELECT statement is required")
    names = CommonTableNames()
    names(statements[0].stmt)
    SelectValidator(names.names)(statements[0].stmt)
    return RawStream()(statements[0].stmt)
