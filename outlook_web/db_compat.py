"""SQLite → MySQL 兼容层。

项目最初以 SQLite 编写，源码中的 SQL 使用 SQLite 方言（`?` 占位符、
`INSERT OR IGNORE`、`datetime('now', ...)` 等）。本模块提供一个与
``sqlite3`` 行为尽量一致的 MySQL 连接包装：

* ``connect(path)``：默认仍返回 SQLite 连接；当配置了 MySQL 时返回兼容连接。
* 参数按值安全转义后内联，避免 pymysql 的 ``%`` 格式化与 SQL 中字面量 ``%`` 冲突。
* 自动翻译常用 SQLite 方言（占位符、INSERT OR IGNORE/REPLACE、ON CONFLICT、
  datetime/strftime、CAST、COLLATE NOCASE、BEGIN IMMEDIATE 等）。
* ``PRAGMA table_info/index_list/index_info`` 通过 information_schema 模拟。
* 行对象兼容 ``sqlite3.Row``（同时支持下标与列名访问、可迭代、可 dict()）。
* 建表 / 建索引 / 触发器 / ALTER 等 DDL 在 MySQL 模式下跳过：MySQL 库的
  表结构由 ``scripts/migrate_to_mysql.py`` 统一创建，避免每次启动重复执行。

配置（环境变量，通常写在项目根目录的 .env，该文件已被 .gitignore 忽略）::

    DB_BACKEND=mysql
    MYSQL_HOST=127.0.0.1
    MYSQL_PORT=3306
    MYSQL_USER=outlook
    MYSQL_PASSWORD=******
    MYSQL_DATABASE=outlookdb

也支持 ``DATABASE_URL=mysql://user:password@host:port/database``。
"""

from __future__ import annotations

import os
import re
import threading
from datetime import date, datetime, time as dt_time
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # pragma: no cover - 依赖缺失时保持 SQLite 可用
    import pymysql
    import pymysql.converters
    import pymysql.cursors
    from pymysql.constants import FIELD_TYPE
except Exception:  # pragma: no cover
    pymysql = None
    FIELD_TYPE = None


_INTEGRITY_ERROR_CODES = {1048, 1062, 1216, 1217, 1264, 1265, 1292, 1364, 1406, 1451, 1452}
_CONNECTION_ERROR_CODES = {1205, 1213, 2006, 2013}


def _translate_mysql_error(exc: BaseException) -> BaseException:
    """把 pymysql 异常转成 sqlite3 异常，业务层现有的 except 分支可继续生效。"""
    import sqlite3

    code = exc.args[0] if getattr(exc, "args", None) else None
    message = str(exc)
    if code in _INTEGRITY_ERROR_CODES:
        return sqlite3.IntegrityError(message)
    if code in _CONNECTION_ERROR_CODES:
        return sqlite3.OperationalError(f"database is locked: {message}")
    return sqlite3.OperationalError(message)


MYSQL_BACKENDS = {"mysql", "mariadb"}
_DDL_PREFIXES = {"CREATE", "ALTER", "DROP", "VACUUM", "REINDEX", "ATTACH", "DETACH", "SAVEPOINT", "RELEASE"}
_SKIP_RESULT_TOKENS = {"PRAGMA"}


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def mysql_config() -> Optional[Dict[str, Any]]:
    """解析 MySQL 连接配置；未启用 MySQL 时返回 None。"""
    backend = _clean(os.getenv("DB_BACKEND") or os.getenv("DATABASE_BACKEND")).lower()
    url = _clean(os.getenv("DATABASE_URL") or os.getenv("MYSQL_URL"))
    if url:
        parsed = parse_database_url(url)
        if parsed:
            return parsed
    if backend not in MYSQL_BACKENDS:
        return None
    return {
        "host": _clean(os.getenv("MYSQL_HOST") or os.getenv("DB_HOST") or "127.0.0.1"),
        "port": int(_clean(os.getenv("MYSQL_PORT") or os.getenv("DB_PORT") or 3306)),
        "user": _clean(os.getenv("MYSQL_USER") or os.getenv("DB_USER")),
        "password": os.getenv("MYSQL_PASSWORD") or os.getenv("DB_PASSWORD") or "",
        "database": _clean(os.getenv("MYSQL_DATABASE") or os.getenv("DB_NAME") or "outlookdb"),
        "charset": _clean(os.getenv("MYSQL_CHARSET")) or "utf8mb4",
    }


def parse_database_url(url: str) -> Optional[Dict[str, Any]]:
    """解析 mysql://user:pass@host:port/db 形式的连接串。"""
    match = re.match(r"^mysql(?:\+\w+)?://(?P<rest>.+)$", url, re.IGNORECASE)
    if not match:
        return None
    rest = match.group("rest")
    credentials, _, location = rest.rpartition("@")
    if not credentials or not location:
        return None
    user, _, password = credentials.partition(":")
    host_port, _, database = location.partition("/")
    host, _, port = host_port.partition(":")
    from urllib.parse import unquote

    return {
        "host": unquote(host) or "127.0.0.1",
        "port": int(port) if port.isdigit() else 3306,
        "user": unquote(user),
        "password": unquote(password),
        "database": unquote(database.split("?")[0]) or "outlookdb",
        "charset": "utf8mb4",
    }


def mysql_enabled() -> bool:
    return mysql_config() is not None


def _require_driver() -> None:
    if pymysql is None:  # pragma: no cover
        raise RuntimeError(
            "已配置 MySQL 但缺少驱动，请先执行：pip install pymysql"
        )


# --------------------------------------------------------------------------- #
# 行对象（兼容 sqlite3.Row）
# --------------------------------------------------------------------------- #
class Row:
    """同时支持 ``row[0]`` 与 ``row['column']`` 的只读行对象。"""

    __slots__ = ("_values", "_index")

    def __init__(self, values: Sequence[Any], index: Dict[str, int]):
        self._values = tuple(values)
        self._index = index

    def keys(self) -> List[str]:
        return list(self._index)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._index[str(key)]]
        except KeyError as exc:
            raise IndexError(f"no such column: {key}") from exc

    def get(self, key: str, default: Any = None) -> Any:
        position = self._index.get(str(key))
        return default if position is None else self._values[position]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key: Any) -> bool:
        if isinstance(key, str):
            return key in self._index
        return key in self._values

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Row):
            return self._values == other._values
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._values)

    def __repr__(self) -> str:
        pairs = ", ".join(f"{k}={v!r}" for k, v in zip(self.keys(), self._values))
        return f"<Row {pairs}>"


def _row_from(cursor: Any) -> Optional[Row]:
    if cursor is None:
        return None
    raw = cursor.fetchone()
    if raw is None:
        return None
    if isinstance(raw, dict):
        return Row(list(raw.values()), {name: i for i, name in enumerate(raw.keys())})
    description = cursor.description or ()
    index = {column[0]: position for position, column in enumerate(description)}
    return Row(raw, index)


# --------------------------------------------------------------------------- #
# SQL 渲染 / 方言翻译
# --------------------------------------------------------------------------- #
_ESCAPE_TABLE: Dict[int, str] = {0: "\\0", 10: "\\n", 13: "\\r", 26: "\\Z", 34: '\\"', 39: "\\'", 92: "\\\\"}


def _escape_string(value: str) -> str:
    if pymysql is not None:
        try:
            return pymysql.converters.escape_string(value)
        except Exception:
            pass
    pieces = []
    for char in value:
        replacement = _ESCAPE_TABLE.get(ord(char))
        pieces.append(replacement if replacement is not None else char)
    return "".join(pieces)


def literal(value: Any) -> str:
    """把 Python 值转成 MySQL 字面量。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value):
            return "NULL"
        return repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, datetime):
        return "'" + value.strftime("%Y-%m-%d %H:%M:%S.%f" if value.microsecond else "%Y-%m-%d %H:%M:%S") + "'"
    if isinstance(value, date):
        return "'" + value.isoformat() + "'"
    if isinstance(value, dt_time):
        return "'" + value.strftime("%H:%M:%S") + "'"
    return "'" + _escape_string(str(value)) + "'"


_SQLITE_TIME_CALL = re.compile(
    r"(?is)\b(datetime|date|time)\s*\(\s*('now'|\"now\"|'localtime'|\"localtime\")\s*((?:,\s*[^()]*)*)\)"
)

_MODIFIER_UNITS = {
    "second": "SECOND",
    "seconds": "SECOND",
    "minute": "MINUTE",
    "minutes": "MINUTE",
    "hour": "HOUR",
    "hours": "HOUR",
    "day": "DAY",
    "days": "DAY",
    "week": "WEEK",
    "weeks": "WEEK",
    "month": "MONTH",
    "months": "MONTH",
    "year": "YEAR",
    "years": "YEAR",
}


def _sqlite_modifier_to_interval(modifier: str) -> Optional[str]:
    text = str(modifier).strip().strip("'\"")
    if text in ("", "localtime"):
        return None
    match = re.match(r"^\s*([+-]?\d+)\s*([a-zA-Z]+)\s*$", text)
    if not match:
        raise ValueError(f"不支持的 SQLite 时间修饰符: {modifier!r}")
    amount = int(match.group(1))
    unit = _MODIFIER_UNITS.get(match.group(2).lower())
    if not unit:
        raise ValueError(f"不支持的 SQLite 时间单位: {modifier!r}")
    sign = "-" if amount < 0 else "+"
    return f"DATE_ADD(UTC_TIMESTAMP(), INTERVAL {sign}{abs(amount)} {unit})"


def _render_time_call(kind: str, args_text: str, params: Sequence[Any], param_index: int) -> Tuple[str, int]:
    """把 datetime('now'[, modifier]) 渲染成 MySQL 表达式。"""
    remainder = args_text.strip()
    modifier: Optional[str] = None
    if remainder:
        remainder = remainder.lstrip(",").strip()
        if remainder == "?":
            if param_index >= len(params):
                raise IndexError("SQL 参数不足，无法渲染 datetime 修饰符")
            modifier = str(params[param_index])
            param_index += 1
        else:
            modifier = remainder.strip().strip("'\"")
    if kind.lower() == "date":
        if modifier:
            return f"DATE({_sqlite_modifier_to_interval(modifier)})", param_index
        return "CURRENT_DATE", param_index
    if kind.lower() == "time":
        return "CURRENT_TIME", param_index
    interval = _sqlite_modifier_to_interval(modifier) if modifier else None
    return (interval or "UTC_TIMESTAMP()"), param_index


def render_sql(sql: str, params: Sequence[Any] = ()) -> str:
    """把 SQLite 风格 SQL 渲染成 MySQL 可执行 SQL（参数内联并转义）。"""
    sql = str(sql)
    params = tuple(params or ())
    param_index = 0
    output: List[str] = []
    index = 0
    length = len(sql)
    time_spans = {m.start(): m for m in _SQLITE_TIME_CALL.finditer(sql)}

    while index < length:
        span = time_spans.get(index)
        if span is not None:
            expression, param_index = _render_time_call(
                span.group(1), span.group(3), params, param_index
            )
            output.append(expression)
            index = span.end()
            continue

        char = sql[index]
        if char in ("'", '"', "`"):
            quote = char
            cursor = index + 1
            output.append(char)
            while cursor < length:
                if sql[cursor] == quote:
                    if cursor + 1 < length and sql[cursor + 1] == quote:
                        output.append(quote * 2)
                        cursor += 2
                        continue
                    output.append(quote)
                    cursor += 1
                    break
                output.append(sql[cursor])
                cursor += 1
            index = cursor
            continue

        if sql.startswith("--", index):
            end = sql.find("\n", index)
            end = length if end == -1 else end
            output.append(sql[index:end])
            index = end
            continue

        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            end = length if end == -1 else end + 2
            output.append(sql[index:end])
            index = end
            continue

        if char == "?":
            if param_index >= len(params):
                raise IndexError(f"SQL 参数不足（第 {param_index + 1} 个占位符）: {sql[:120]}")
            output.append(literal(params[param_index]))
            param_index += 1
            index += 1
            continue

        output.append(char)
        index += 1

    if param_index < len(params):
        raise IndexError(f"SQL 参数过多：语句使用 {param_index} 个，传入 {len(params)} 个")

    return translate_sql("".join(output))


_INSERT_OR = re.compile(r"(?is)^\s*INSERT\s+OR\s+(REPLACE|IGNORE|ABORT|FAIL|ROLLBACK)\s+")
_ON_CONFLICT_UPDATE = re.compile(
    r"(?is)\s+ON\s+CONFLICT\s*\([^)]*\)\s+DO\s+UPDATE\s+SET\s+(?P<assignments>.*?)(?P<where>\s+WHERE\s+.*)?$"
)
_ON_CONFLICT_ANY = re.compile(r"(?is)\s+ON\s+CONFLICT\s*\([^)]*\)\s+DO\s+NOTHING\s*")

_STRFTIME_S = re.compile(r"(?is)strftime\s*\(\s*'%s'\s*,\s*([^)]+?)\s*\)")
_STRFTIME_GENERIC = re.compile(r"(?is)strftime\s*\(\s*'([^']+)'\s*,\s*([^)]+?)\s*\)")
_CAST_AS_REAL = re.compile(r"(?is)CAST\s*\(\s*([^()]*(?:\([^()]*\))?[^()]*)\s+AS\s+REAL\s*\)")
_CAST_AS_INTEGER = re.compile(r"(?is)CAST\s*\(\s*([^()]*(?:\([^()]*\))?[^()]*)\s+AS\s+INTEGER\s*\)")

_SETTINGS_KEY_COLUMN = re.compile(r"(?<![A-Za-z0-9_`'\"])key(?![A-Za-z0-9_`'\"])")

_STRFTIME_FORMAT_MAP = {
    "%Y": "%Y", "%m": "%m", "%d": "%d", "%H": "%H", "%M": "%i", "%S": "%s",
    "%f": "%f", "%j": "%j", "%w": "%w", "%s": "%s",
}


def _convert_strftime_format(fmt: str) -> str:
    for source, target in _STRFTIME_FORMAT_MAP.items():
        fmt = fmt.replace(source, target)
    return fmt


def translate_sql(sql: str) -> str:
    """把渲染后的 SQL 中的 SQLite 方言替换为 MySQL 语法。"""
    text = sql

    match = _INSERT_OR.match(text)
    if match:
        keyword = match.group(1).upper()
        if keyword == "REPLACE":
            text = re.sub(r"(?is)^\s*INSERT\s+OR\s+REPLACE", "REPLACE", text, count=1)
        elif keyword == "IGNORE":
            text = re.sub(r"(?is)^\s*INSERT\s+OR\s+IGNORE", "INSERT IGNORE", text, count=1)
        else:
            text = re.sub(r"(?is)^\s*INSERT\s+OR\s+\w+", "INSERT", text, count=1)

    conflict = _ON_CONFLICT_UPDATE.search(text)
    if conflict:
        assignments = re.sub(r"(?i)\bexcluded\.(\w+)", r"VALUES(\1)", conflict.group("assignments"))
        # MySQL 的 ON DUPLICATE KEY UPDATE 不支持额外 WHERE，忽略之以保证语句可用
        text = text[: conflict.start()] + " ON DUPLICATE KEY UPDATE " + assignments
    else:
        text = _ON_CONFLICT_ANY.sub("", text)

    text = re.sub(r"(?is)\bCOLLATE\s+NOCASE\b", "", text)
    text = _STRFTIME_S.sub(lambda m: f"UNIX_TIMESTAMP({m.group(1).strip()})", text)
    text = _STRFTIME_GENERIC.sub(
        lambda m: f"DATE_FORMAT({m.group(2).strip()}, '{_convert_strftime_format(m.group(1))}')", text
    )
    text = _CAST_AS_REAL.sub(lambda m: f"({m.group(1).strip()} + 0.0)", text)
    text = _CAST_AS_INTEGER.sub(lambda m: f"CAST({m.group(1).strip()} AS SIGNED)", text)
    text = re.sub(r"(?is)\bjulianday\s*\(\s*'now'\s*\)", "(UNIX_TIMESTAMP()/86400.0 + 2440587.5)", text)
    text = re.sub(r"(?is)\bAUTOINCREMENT\b", "AUTO_INCREMENT", text)
    text = re.sub(r"(?is)^\s*BEGIN\s+(?:IMMEDIATE|EXCLUSIVE|DEFERRED)\s*$", "START TRANSACTION", text)
    text = re.sub(r"(?is)^\s*BEGIN\s*$", "START TRANSACTION", text)
    # settings 表的列名 key 是 MySQL 保留字，源码里的 SQL 未加引号，这里补上反引号
    if re.search(r"(?i)\bsettings\b", text):
        text = _SETTINGS_KEY_COLUMN.sub("`key`", text)
    return text


# --------------------------------------------------------------------------- #
# 语句分类
# --------------------------------------------------------------------------- #
_STATEMENT_HEAD = re.compile(r"(?is)^\s*([A-Za-z]+)")


def statement_token(sql: str) -> str:
    match = _STATEMENT_HEAD.match(sql)
    return match.group(1).upper() if match else ""


_PRAGMA_TABLE_INFO = re.compile(r"(?is)^\s*PRAGMA\s+(?:[\w`]+\.)?table_info\s*\(\s*[`'\"]?([\w]+)[`'\"]?\s*\)")
_PRAGMA_INDEX_LIST = re.compile(r"(?is)^\s*PRAGMA\s+(?:[\w`]+\.)?index_list\s*\(\s*[`'\"]?([\w]+)[`'\"]?\s*\)")
_PRAGMA_INDEX_INFO = re.compile(r"(?is)^\s*PRAGMA\s+(?:[\w`]+\.)?index_info\s*\(\s*[`'\"]?([\w]+)[`'\"]?\s*\)")
_PRAGMA_FOREIGN_KEYS = re.compile(r"(?is)^\s*PRAGMA\s+(?:[\w`]+\.)?foreign_keys\s*=\s*(ON|OFF|1|0)")


# --------------------------------------------------------------------------- #
# MySQL 连接 / 游标
# --------------------------------------------------------------------------- #
class Cursor:
    """模拟 ``sqlite3.Cursor`` 的 MySQL 游标。"""

    def __init__(self, connection: "Connection"):
        self.connection = connection
        self._cursor = None
        self._rows: Optional[List[Row]] = None
        self._description: Optional[Tuple[Any, ...]] = None
        self._lastrowid: Optional[int] = None
        self._rowcount: int = -1
        self._position = 0

    # -- 内部 ---------------------------------------------------------------
    def _reset(self) -> None:
        self._rows = None
        self._description = None
        self._lastrowid = None
        self._rowcount = -1
        self._position = 0

    def _set_rows(self, rows: List[Row], description: Optional[Tuple[Any, ...]] = None) -> None:
        self._rows = rows
        self._description = description
        self._rowcount = len(rows)
        self._position = 0

    def _raw(self):
        if self._cursor is None:
            self._cursor = self.connection._raw_connection().cursor()
        return self._cursor

    def _run_pragma(self, sql: str) -> bool:
        match = _PRAGMA_TABLE_INFO.match(sql)
        if match:
            table = match.group(1)
            rows = self.connection._query_information_schema(
                "SELECT ordinal_position - 1 AS cid, column_name, data_type, is_nullable, "
                "column_default, column_key FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (self.connection.database, table),
            )
            description = tuple(
                (name, None, None, None, None, None, None, None)
                for name in ("cid", "name", "type", "notnull", "dflt_value", "pk")
            )
            wrapped = [
                Row((row["cid"], row["column_name"], row["data_type"],
                     1 if row["is_nullable"] == "NO" else 0,
                     row["column_default"], 1 if row["column_key"] == "PRI" else 0), {
                         "cid": 0, "name": 1, "type": 2, "notnull": 3, "dflt_value": 4, "pk": 5})
                for row in rows
            ]
            self._set_rows(wrapped, description)
            return True

        match = _PRAGMA_INDEX_LIST.match(sql)
        if match:
            table = match.group(1)
            rows = self.connection._query_information_schema(
                "SELECT index_name, MIN(non_unique) AS non_unique FROM information_schema.statistics "
                "WHERE table_schema = %s AND table_name = %s GROUP BY index_name ORDER BY index_name",
                (self.connection.database, table),
            )
            description = tuple(
                (name, None, None, None, None, None, None, None)
                for name in ("seq", "name", "unique", "origin", "partial")
            )
            wrapped = [
                Row((position, row["index_name"], 0 if row["non_unique"] == 0 else 1, "c", 0),
                    {"seq": 0, "name": 1, "unique": 2, "origin": 3, "partial": 4})
                for position, row in enumerate(rows)
            ]
            self._set_rows(wrapped, description)
            return True

        match = _PRAGMA_INDEX_INFO.match(sql)
        if match:
            index_name = match.group(1)
            rows = self.connection._query_information_schema(
                "SELECT seq_in_index - 1 AS seqno, column_name FROM information_schema.statistics "
                "WHERE table_schema = %s AND index_name = %s ORDER BY seq_in_index",
                (self.connection.database, index_name),
            )
            description = tuple(
                (name, None, None, None, None, None, None, None)
                for name in ("seqno", "cid", "name")
            )
            wrapped = [
                Row((row["seqno"], row["seqno"], row["column_name"]),
                    {"seqno": 0, "cid": 1, "name": 2})
                for row in rows
            ]
            self._set_rows(wrapped, description)
            return True

        match = _PRAGMA_FOREIGN_KEYS.match(sql)
        if match:
            self._set_rows([], ())
            return True

        # 其它 PRAGMA 一律忽略
        self._set_rows([], ())
        return True

    # -- sqlite3.Cursor 接口 ------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()):
        self._reset()
        text = str(sql).strip()
        if statement_token(text) == "PRAGMA":
            self._run_pragma(text)
            return self
        if statement_token(text) in _DDL_PREFIXES:
            # MySQL 表结构由迁移脚本统一创建，运行期跳过 DDL / 迁移语句。
            self._set_rows([], ())
            return self

        rendered = render_sql(text, params)
        cursor = self._raw()
        try:
            cursor.execute(rendered)
        except pymysql.err.MySQLError as exc:
            raise _translate_mysql_error(exc) from None
        token = statement_token(text)
        self._lastrowid = cursor.lastrowid if token in {"INSERT", "REPLACE"} else None
        self._rowcount = cursor.rowcount
        if cursor.description:
            self._description = cursor.description
            self._position = 0
            self._rows = None
        else:
            self._set_rows([], None)
            self._rowcount = cursor.rowcount
        self.connection._note_statement(text, self._rowcount)
        return self

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]):
        self._reset()
        total = 0
        last_id = None
        for params in seq_of_params:
            self.execute(sql, params)
            total += max(self._rowcount, 0)
            if self._lastrowid is not None:
                last_id = self._lastrowid
        self._set_rows([], None)
        self._rowcount = total
        self._lastrowid = last_id
        return self

    def executescript(self, script: str):
        self._reset()
        for statement in _split_script(str(script)):
            self.execute(statement)
        return self

    def fetchone(self) -> Optional[Row]:
        if self._rows is None:
            raw = self._raw()
            row = _row_from(raw) if raw.description else None
            return row
        if self._position >= len(self._rows):
            return None
        row = self._rows[self._position]
        self._position += 1
        return row

    def fetchall(self) -> List[Row]:
        if self._rows is not None:
            rows = self._rows[self._position:]
            self._position = len(self._rows)
            return rows
        rows = []
        raw = self._raw()
        if raw.description:
            while True:
                row = _row_from(raw)
                if row is None:
                    break
                rows.append(row)
        return rows

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    @property
    def description(self):
        return self._description

    @property
    def rowcount(self) -> int:
        return self._rowcount if self._rowcount is not None else -1

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid

    def close(self) -> None:
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None


def _split_script(script: str) -> List[str]:
    statements: List[str] = []
    current: List[str] = []
    index = 0
    length = len(script)
    while index < length:
        char = script[index]
        if char in ("'", '"'):
            quote = char
            current.append(char)
            index += 1
            while index < length:
                current.append(script[index])
                if script[index] == quote:
                    if index + 1 < length and script[index + 1] == quote:
                        current.append(quote)
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == ";":
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


class Connection:
    """模拟 ``sqlite3.Connection`` 的 MySQL 连接。"""

    def __init__(self, config: Dict[str, Any], timeout: float = 10.0):
        self.config = config
        self.database = config["database"]
        self.timeout = timeout
        self._raw = None
        self._lock = threading.RLock()
        self._row_factory = None
        self._write_counter = 0
        self._dirty = False

    # -- 连接管理 -----------------------------------------------------------
    def _build_converter(self):
        conversions = dict(pymysql.converters.conversions)
        text = lambda value, *_: value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)

        def as_text(value, *_args):
            if value is None:
                return None
            if isinstance(value, (bytes, bytearray)):
                return value.decode("utf-8", "replace")
            return str(value)

        conversions[FIELD_TYPE.DATETIME] = as_text
        conversions[FIELD_TYPE.TIMESTAMP] = as_text
        conversions[FIELD_TYPE.DATE] = as_text
        conversions[FIELD_TYPE.TIME] = as_text
        conversions[FIELD_TYPE.NEWDATE] = as_text
        return conversions

    def _raw_connection(self):
        if self._raw is None:
            _require_driver()
            self._raw = pymysql.connect(
                host=self.config["host"],
                port=int(self.config["port"]),
                user=self.config["user"],
                password=self.config["password"],
                database=self.config["database"],
                charset=self.config.get("charset") or "utf8mb4",
                autocommit=False,
                connect_timeout=max(int(self.timeout), 3),
                read_timeout=60,
                write_timeout=60,
                conv=self._build_converter(),
            )
            with self._raw.cursor() as cursor:
                cursor.execute("SET time_zone = '+00:00'")
        else:
            self._raw.ping(reconnect=True)
        return self._raw

    @property
    def row_factory(self):
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._row_factory = value

    @property
    def total_changes(self) -> int:
        return self._write_counter

    @property
    def in_transaction(self) -> bool:
        return self._dirty

    # -- 接口 ---------------------------------------------------------------
    def cursor(self) -> Cursor:
        return Cursor(self)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor:
        return self.cursor().execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> Cursor:
        return self.cursor().executemany(sql, seq_of_params)

    def executescript(self, script: str) -> Cursor:
        return self.cursor().executescript(script)

    def commit(self) -> None:
        with self._lock:
            if self._raw is not None:
                try:
                    self._raw.commit()
                except pymysql.err.MySQLError as exc:
                    raise _translate_mysql_error(exc) from None
            self._dirty = False

    def rollback(self) -> None:
        with self._lock:
            if self._raw is not None:
                try:
                    self._raw.rollback()
                except pymysql.err.MySQLError as exc:
                    raise _translate_mysql_error(exc) from None
            self._dirty = False

    def close(self) -> None:
        with self._lock:
            if self._raw is not None:
                try:
                    self._raw.close()
                finally:
                    self._raw = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    # -- 内部 ---------------------------------------------------------------
    def _note_statement(self, sql: str, rowcount: int) -> None:
        token = statement_token(sql)
        if token in {"SELECT", "SHOW", "DESCRIBE", "EXPLAIN", "PRAGMA", "SET"}:
            return
        if rowcount and rowcount > 0:
            self._write_counter += rowcount
        elif token in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            self._write_counter += max(rowcount, 0)
        self._dirty = True

    def _query_information_schema(self, sql: str, params: Sequence[Any]) -> List[Dict[str, Any]]:
        raw = self._raw_connection()
        try:
            with raw.cursor(pymysql.cursors.DictCursor) as cursor:
                cursor.execute(sql, tuple(params))
                return list(cursor.fetchall())
        except pymysql.err.MySQLError as exc:
            raise _translate_mysql_error(exc) from None


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def table_exists(connection: Any, table_name: str) -> bool:
    """判断表是否存在（同时兼容 SQLite 连接与 MySQL 兼容连接）。"""
    if isinstance(connection, Connection):
        rows = connection._query_information_schema(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = %s",
            (table_name,),
        )
        return bool(rows)
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def connect(database: Optional[str] = None, timeout: float = 10.0, **kwargs) -> Any:
    """获取数据库连接：配置了 MySQL 时返回兼容连接，否则返回 sqlite3 连接。"""
    config = mysql_config()
    if config is not None:
        return Connection(config, timeout=timeout or 10.0)
    import sqlite3

    if database is None:
        raise TypeError("SQLite 模式需要提供数据库路径")
    return sqlite3.connect(database, timeout=timeout, **kwargs)


def describe_backend() -> str:
    config = mysql_config()
    if config is None:
        return "sqlite"
    return f"mysql {config['user']}@{config['host']}:{config['port']}/{config['database']}"
