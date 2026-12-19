"""
Helpers that let MeshView run on MySQL / MariaDB next to SQLite and PostgreSQL.

- ``STRING``: plain strings stay unbounded on SQLite/PostgreSQL, but MySQL needs a VARCHAR length.
- ``mysql_engine_options()``: pool and session settings for long running MySQL connections.
- MySQL has no ``NULLS LAST``; the compiler hook below rewrites it into an equivalent ORDER BY.
"""

from sqlalchemy import String
from sqlalchemy.engine.url import URL
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression

MYSQL_DIALECTS = ("mysql", "mariadb")

# 255 characters of utf8mb4 still fit in an InnoDB index key (3072 bytes).
MYSQL_VARCHAR_LENGTH = 255

STRING = String().with_variant(String(MYSQL_VARCHAR_LENGTH), *MYSQL_DIALECTS)


def is_mysql(url: URL) -> bool:
    return url.get_backend_name() in MYSQL_DIALECTS


def mysql_engine_options() -> dict:
    return {
        # The server drops idle connections (wait_timeout) and restarts drop all of them;
        # without this the next query on a pooled connection fails.
        "pool_pre_ping": True,
        "pool_recycle": 3600,
        # Timestamps are stored as epoch microseconds; keep FROM_UNIXTIME() in UTC like
        # SQLite's 'unixepoch', whatever the server time zone is.
        "connect_args": {"init_command": "SET time_zone = '+00:00'"},
    }


@compiles(UnaryExpression, *MYSQL_DIALECTS)
def _mysql_nulls_last(element, compiler, **kw):
    if element.modifier is not operators.nulls_last_op:
        return compiler.visit_unary(element, **kw)

    ordered = element.element
    if isinstance(ordered, UnaryExpression) and ordered.modifier is operators.desc_op:
        # MySQL sorts NULL as the smallest value, so DESC already puts it last.
        return compiler.process(ordered, **kw)

    # ASC (explicit or implied): sort the NULL rows after the others first.
    expression = ordered.element if isinstance(ordered, UnaryExpression) else ordered
    return f"{compiler.process(expression, **kw)} IS NULL, {compiler.process(ordered, **kw)}"
