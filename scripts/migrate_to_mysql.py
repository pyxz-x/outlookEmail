"""把 SQLite 版 outlookEmail 数据结构迁移到 MySQL（outlookdb）。

用法（凭据一律从环境变量 / .env 读取，不写死在脚本里）：

    DB_BACKEND=mysql MYSQL_HOST=127.0.0.1 MYSQL_PORT=3306 \
    MYSQL_USER=outlook MYSQL_PASSWORD='...' MYSQL_DATABASE=outlookdb \
    python scripts/migrate_to_mysql.py

可选参数：
    --sqlite PATH        源 SQLite 数据库，默认 data/outlook_accounts.db
    --recreate           先删除目标库中的同名表再重建
    --skip-data          只建表结构，不拷贝数据
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import pymysql
from pymysql.constants import CLIENT

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

INDEX_BYTE_BUDGET = 3000
ISO_TEXT_SAMPLE = re.compile(r"^\d{4}-\d{2}-\d{2}T")


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def load_env() -> None:
    for name in (".env", ".env.local"):
        path = os.path.join(ROOT, name)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value


def mysql_settings() -> Dict[str, object]:
    return {
        "host": os.getenv("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.getenv("MYSQL_PORT", "3306") or 3306),
        "user": os.getenv("MYSQL_USER", "root"),
        "password": os.getenv("MYSQL_PASSWORD", ""),
        "database": os.getenv("MYSQL_DATABASE", "outlookdb"),
    }


def mysql_connection() -> pymysql.connections.Connection:
    settings = mysql_settings()
    return pymysql.connect(
        host=settings["host"],
        port=settings["port"],
        user=settings["user"],
        password=settings["password"],
        database=settings["database"],
        charset="utf8mb4",
        autocommit=True,
        client_flag=CLIENT.MULTI_STATEMENTS,
        init_command="SET time_zone='+00:00'",
    )


# --------------------------------------------------------------------------- #
# 读取 SQLite 结构
# --------------------------------------------------------------------------- #
def sqlite_introspection(db_path: str) -> Dict[str, dict]:
    import sqlite3

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    tables: Dict[str, dict] = {}
    names = [row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    for name in names:
        columns = [dict(row) for row in con.execute(f'PRAGMA table_info("{name}")')]
        indexes = []
        for index in con.execute(f'PRAGMA index_list("{name}")'):
            index = dict(index)
            index_columns = []
            for info in con.execute(f'PRAGMA index_info("{index["name"]}")'):
                info = dict(info)
                index_columns.append({"name": info.get("name"), "seq": info.get("seqno")})
            indexes.append({
                "name": index["name"],
                "unique": bool(index["unique"]),
                "origin": index.get("origin") or "",
                "partial": bool(index.get("partial")),
                "columns": index_columns,
            })
        foreign_keys = []
        for fk in con.execute(f'PRAGMA foreign_key_list("{name}")'):
            fk = dict(fk)
            foreign_keys.append({
                "id": fk["id"],
                "seq": fk["seq"],
                "table": fk["table"],
                "from": fk["from"],
                "to": fk["to"],
                "on_delete": (fk["on_delete"] or "NO ACTION").upper(),
                "on_update": (fk["on_update"] or "NO ACTION").upper(),
            })
        tables[name] = {
            "name": name,
            "columns": columns,
            "indexes": indexes,
            "foreign_keys": foreign_keys,
        }
    con.close()
    return tables


def sqlite_rows(db_path: str) -> Dict[str, Tuple[List[str], List[tuple]]]:
    import sqlite3

    con = sqlite3.connect(db_path)
    data: Dict[str, Tuple[List[str], List[tuple]]] = {}
    for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        cursor = con.execute(f'SELECT * FROM "{name}"')
        columns = [item[0] for item in cursor.description]
        data[name] = (columns, cursor.fetchall())
    con.close()
    return data


def iso_timestamp_columns(db_path: str, tables: Dict[str, dict]) -> set:
    """应用会把 ISO-8601 字符串写进部分 TIMESTAMP 列，MySQL DATETIME 会截断，改存 VARCHAR。"""
    import sqlite3

    con = sqlite3.connect(db_path)
    result = set()
    for table in tables.values():
        for column in table["columns"]:
            if not re.search(r"TIMESTAMP|DATETIME", str(column["type"]), re.IGNORECASE):
                continue
            for (value,) in con.execute(
                f'SELECT "{column["name"]}" FROM "{table["name"]}" '
                f'WHERE "{column["name"]}" IS NOT NULL LIMIT 200'
            ):
                if isinstance(value, str) and ISO_TEXT_SAMPLE.match(value.strip()):
                    result.add((table["name"], column["name"]))
                    break
    con.close()
    return result


# --------------------------------------------------------------------------- #
# 生成 MySQL DDL
# --------------------------------------------------------------------------- #
def is_text_type(declaration: str) -> bool:
    value = declaration.upper()
    if any(token in value for token in ("INT", "REAL", "DOUBLE", "FLOAT", "BLOB", "TIMESTAMP", "DATETIME")):
        return False
    return True


def column_type(table: dict, column: dict, iso_columns: set, forced_varchar: set,
                varchar_lengths: Dict[Tuple[str, str], int],
                text_lengths: Optional[Dict[Tuple[str, str], int]] = None) -> str:
    declaration = str(column["type"] or "TEXT")
    name = column["name"]
    key = (table["name"], name)
    if re.search(r"INT", declaration, re.IGNORECASE):
        return "BIGINT"
    if re.search(r"REAL|DOUBLE|FLOAT", declaration, re.IGNORECASE):
        return "DOUBLE"
    if re.search(r"BLOB", declaration, re.IGNORECASE):
        return "LONGBLOB"
    if re.search(r"TIMESTAMP|DATETIME", declaration, re.IGNORECASE):
        if key in iso_columns:
            return "VARCHAR(64)"
        return "DATETIME"
    length = varchar_lengths.get(key)
    if length:
        return f"VARCHAR({length})"
    if key in forced_varchar:
        return "VARCHAR(255)"
    # MySQL 5.7 的 TEXT/LONGTEXT 不允许 DEFAULT，带默认值的文本列用 VARCHAR，
    # 长度按现有数据的最大长度留出余量，避免像 refresh_token 这类长文本被截断
    if column.get("dflt_value") not in (None, "", "NULL"):
        observed = (text_lengths or {}).get(key, 0)
        planned = max(255, min(observed + 64, 8000))
        if planned <= 8000:
            return f"VARCHAR({planned})"
    return "LONGTEXT"


def collect_varchar_lengths(tables: Dict[str, dict], forced_varchar: set) -> Dict[Tuple[str, str], int]:
    lengths: Dict[Tuple[str, str], int] = {}

    def shrink(entries: List[Tuple[str, str]]) -> None:
        # utf8mb4 下一个字符最多占 4 字节，逐级降低长度直到整条索引放进 InnoDB 前缀限制
        for candidate in (255, 191, 128, 100, 64):
            if candidate * 4 * len(entries) <= INDEX_BYTE_BUDGET:
                for entry in entries:
                    lengths[entry] = min(lengths.get(entry, candidate), candidate)
                return
        for entry in entries:
            lengths[entry] = 64

    for table in tables.values():
        text_columns = {
            column["name"] for column in table["columns"]
            if is_text_type(str(column["type"] or "TEXT"))
        }
        for index in table["indexes"]:
            names = [col["name"] for col in index["columns"] if col["name"] in text_columns]
            if not names:
                continue
            entries = [(table["name"], name) for name in names]
            if len(entries) == 1:
                lengths[entries[0]] = min(lengths.get(entries[0], 255), 255)
                continue
            shrink(entries)
    # 外键两侧长度必须一致
    for table in tables.values():
        for fk in table["foreign_keys"]:
            parent = tables.get(fk["table"])
            if not parent:
                continue
            for column in table["columns"]:
                if column["name"] != fk["from"]:
                    continue
                parent_column = next((c for c in parent["columns"] if c["name"] == fk["to"]), None)
                if not parent_column:
                    continue
                if is_text_type(str(column["type"] or "TEXT")) or is_text_type(str(parent_column["type"] or "TEXT")):
                    child_key = (table["name"], column["name"])
                    parent_key = (parent["name"], parent_column["name"])
                    forced_varchar.add(child_key)
                    forced_varchar.add(parent_key)
    for entry in forced_varchar:
        lengths.setdefault(entry, 255)
    return lengths


def safe_identifier(name: str) -> str:
    if len(name) <= 64:
        return name
    import hashlib
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[:54]}_{digest}"


def render_default(value: Optional[str]) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.upper() == "NULL":
        return ""
    if text.upper() == "CURRENT_TIMESTAMP":
        return " DEFAULT CURRENT_TIMESTAMP"
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return f" DEFAULT {text}"
    if (text.startswith("'") and text.endswith("'")) or (text.startswith('"') and text.endswith('"')):
        inner = text[1:-1].replace("\\", "\\\\").replace("'", "''")
        return f" DEFAULT '{inner}'"
    if re.search(r"datetime\(|strftime\(|julianday", text, re.IGNORECASE):
        return ""
    return f" DEFAULT '{text.replace(chr(39), chr(39) * 2)}'"


SKIP_INDEX_REASONS = {
    "idx_cloudflare_channels_name_lower": "MySQL 5.7 不支持函数索引；name 列为 utf8mb4_unicode_ci，唯一键已大小写不敏感",
    "idx_cloudflare_channels_single_default": "MySQL 5.7 不支持部分索引；由应用层保证只有一个默认渠道",
}


def build_create_table(table: dict, tables: Dict[str, dict], iso_columns: set,
                       forced_varchar: set, varchar_lengths: Dict[Tuple[str, str], int],
                       text_lengths: Optional[Dict[Tuple[str, str], int]] = None) -> str:
    lines: List[str] = []
    primary = [column for column in table["columns"] if column["pk"]]
    primary_names = [column["name"] for column in sorted(primary, key=lambda c: c["pk"])]
    for column in table["columns"]:
        name = column["name"]
        ctype = column_type(table, column, iso_columns, forced_varchar, varchar_lengths, text_lengths)
        null_sql = " NOT NULL" if column["notnull"] or column["pk"] else " NULL"
        default_sql = render_default(column.get("dflt_value"))
        if ctype in ("LONGTEXT", "LONGBLOB"):
            default_sql = ""
        extra = ""
        if column["pk"] and len(primary) == 1 and re.search(r"INT", str(column["type"]), re.IGNORECASE):
            extra = " AUTO_INCREMENT"
        lines.append(f"  `{name}` {ctype}{null_sql}{default_sql}{extra}")
    if primary_names:
        lines.append("  PRIMARY KEY (" + ", ".join(f"`{name}`" for name in primary_names) + ")")
    for index in table["indexes"]:
        if index["origin"] == "pk" or not index["unique"]:
            continue
        names = [col["name"] for col in index["columns"] if col["name"]]
        if not names:
            continue
        if index["name"] in SKIP_INDEX_REASONS:
            continue
        label = index["name"] if index["origin"] == "c" else f"ux_{table['name']}_{'_'.join(names)}"
        lines.append(f"  UNIQUE KEY `{safe_identifier(label)}` (" + ", ".join(f"`{name}`" for name in names) + ")")
    body = ",\n".join(lines)
    return (
        f"CREATE TABLE `{table['name']}` (\n{body}\n) "
        "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    )


def build_indexes(table: dict) -> List[str]:
    statements: List[str] = []
    for index in table["indexes"]:
        if index["unique"] or index["origin"] == "pk":
            continue
        names = [col["name"] for col in index["columns"] if col["name"]]
        if not names:
            continue
        statements.append(
            f"CREATE INDEX `{safe_identifier(index['name'])}` ON `{table['name']}` ("
            + ", ".join(f"`{name}`" for name in names) + ")"
        )
    return statements


def build_foreign_keys(table: dict, tables: Dict[str, dict]) -> List[str]:
    grouped: Dict[int, List[dict]] = {}
    for fk in table["foreign_keys"]:
        grouped.setdefault(fk["id"], []).append(fk)
    statements: List[str] = []
    for number, (fk_id, entries) in enumerate(sorted(grouped.items())):
        entries = sorted(entries, key=lambda item: item["seq"])
        parent = tables.get(entries[0]["table"])
        if not parent:
            continue
        child_columns = [f"`{entry['from']}`" for entry in entries]
        parent_columns = [f"`{entry['to']}`" for entry in entries]
        on_delete = entries[0]["on_delete"]
        if on_delete == "NO ACTION":
            on_delete = "RESTRICT"
        name = safe_identifier(f"fk_{table['name']}_{'_'.join(entry['from'] for entry in entries)}_{fk_id}")
        statements.append(
            f"ALTER TABLE `{table['name']}` ADD CONSTRAINT `{name}` "
            f"FOREIGN KEY ({', '.join(child_columns)}) REFERENCES `{parent['name']}` "
            f"({', '.join(parent_columns)}) ON DELETE {on_delete} ON UPDATE {entries[0]['on_update']}"
        )
    return statements


# MySQL 5.7 每个 (表, 触发时机, 事件) 只能有一个触发器，
# 原来 SQLite 的 forwarding_account_moved 与 icloud_mailbox_status 都是 accounts 的 AFTER UPDATE，需要合并。
TRIGGER_STATEMENTS = [
    """
CREATE TRIGGER `forwarding_account_deleted` AFTER DELETE ON `accounts` FOR EACH ROW
BEGIN
    DELETE FROM `forwarding_policies` WHERE scope_type='account' AND scope_id=OLD.id;
    UPDATE `forwarding_deliveries` SET status='cancelled', claim_token=NULL
        WHERE status IN ('pending','failed','blocked','sending') AND event_id IN
        (SELECT id FROM `forwarding_events` WHERE source_type='account' AND source_id=OLD.id);
END
""",
    """
CREATE TRIGGER `forwarding_group_deleted` AFTER DELETE ON `groups` FOR EACH ROW
BEGIN
    DELETE FROM `forwarding_policies` WHERE scope_type='group' AND scope_id=OLD.id;
END
""",
    """
CREATE TRIGGER `accounts_after_update` AFTER UPDATE ON `accounts` FOR EACH ROW
BEGIN
    IF NOT (OLD.group_id <=> NEW.group_id) THEN
        REPLACE INTO `forwarding_account_boundaries` VALUES (NEW.id, UNIX_TIMESTAMP());
    END IF;
    IF NOT (OLD.status <=> NEW.status) THEN
        UPDATE `icloud_accounts` SET config_version=config_version+1 WHERE mailbox_account_id=NEW.id;
        IF NEW.status <> 'active' THEN
            DELETE FROM `account_aliases` WHERE icloud_alias_id IN
                (SELECT h.id FROM `icloud_hme_aliases` h
                 JOIN `icloud_accounts` a ON a.id=h.account_id
                 WHERE a.mailbox_account_id=NEW.id);
        END IF;
    END IF;
END
""",
    """
CREATE TRIGGER `icloud_mailbox_delete` BEFORE DELETE ON `accounts` FOR EACH ROW
BEGIN
    UPDATE `icloud_accounts` SET binding_lost=1, config_version=config_version+1
        WHERE mailbox_account_id=OLD.id;
    DELETE FROM `account_aliases` WHERE icloud_alias_id IN
        (SELECT h.id FROM `icloud_hme_aliases` h
         JOIN `icloud_accounts` a ON a.id=h.account_id
         WHERE a.mailbox_account_id=OLD.id);
END
""",
    """
CREATE TRIGGER `icloud_primary_insert` BEFORE INSERT ON `accounts` FOR EACH ROW
BEGIN
    IF EXISTS (SELECT 1 FROM `icloud_hme_aliases` WHERE address=LOWER(TRIM(NEW.email)))
       AND NOT EXISTS (SELECT 1 FROM `accounts` WHERE LOWER(email)=LOWER(TRIM(NEW.email))) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='iCloud 托管地址不能作为普通主邮箱导入';
    END IF;
END
""",
    """
CREATE TRIGGER `icloud_primary_update` BEFORE UPDATE ON `accounts` FOR EACH ROW
BEGIN
    IF NOT (LOWER(NEW.email) <=> LOWER(OLD.email))
       AND EXISTS (SELECT 1 FROM `icloud_hme_aliases` WHERE address=LOWER(TRIM(NEW.email))) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='iCloud 托管地址不能改为普通主邮箱';
    END IF;
END
""",
]


def convert_value(column: dict, value, iso_columns: set, table_name: str):
    if value is None:
        return None
    declared = str(column["type"] or "")
    key = (table_name, column["name"])
    if re.search(r"TIMESTAMP|DATETIME", declared, re.IGNORECASE) and key not in iso_columns:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            text = text.replace("T", " ")
            if len(text) == 10:
                text += " 00:00:00"
            return text[:19]
        return value
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "")
    return value


def text_max_lengths(data: Dict[str, Tuple[List[str], List[tuple]]]) -> Dict[Tuple[str, str], int]:
    """统计每个文本列现有数据的最大字符数，用来给带默认值的文本列选 VARCHAR 长度。"""
    lengths: Dict[Tuple[str, str], int] = {}
    for table_name, (columns, rows) in data.items():
        for position, column in enumerate(columns):
            longest = 0
            for row in rows:
                value = row[position]
                if isinstance(value, str) and len(value) > longest:
                    longest = len(value)
            lengths[(table_name, column)] = longest
    return lengths


def main() -> int:
    parser = argparse.ArgumentParser(description="SQLite -> MySQL 数据库结构与数据迁移")
    parser.add_argument("--sqlite", default=os.path.join(ROOT, "data", "outlook_accounts.db"))
    parser.add_argument("--recreate", action="store_true")
    parser.add_argument("--skip-data", action="store_true")
    args = parser.parse_args()

    load_env()
    if not os.path.exists(args.sqlite):
        print(f'源 SQLite 不存在：{args.sqlite}', file=sys.stderr)
        return 2

    tables = sqlite_introspection(args.sqlite)
    iso_columns = iso_timestamp_columns(args.sqlite, tables)
    forced_varchar: set = set()
    varchar_lengths = collect_varchar_lengths(tables, forced_varchar)
    data = None if args.skip_data else sqlite_rows(args.sqlite)
    text_lengths = text_max_lengths(data) if data else {}

    connection = mysql_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT DATABASE()")
            database = cursor.fetchone()[0]
            print(f"目标库：{database}")
            if args.recreate:
                cursor.execute("SET FOREIGN_KEY_CHECKS=0")
                for table in tables:
                    cursor.execute(f"DROP TABLE IF EXISTS `{table}`")
                cursor.execute("SET FOREIGN_KEY_CHECKS=1")

        ordered = list(tables.values())
        with connection.cursor() as cursor:
            for table in ordered:
                cursor.execute(build_create_table(table, tables, iso_columns, forced_varchar,
                                                  varchar_lengths, text_lengths))
        print(f"已创建 {len(ordered)} 张表")

        if not args.skip_data:
            data = data or sqlite_rows(args.sqlite)
            with connection.cursor() as cursor:
                cursor.execute("SET FOREIGN_KEY_CHECKS=0")
                for table in ordered:
                    name = table["name"]
                    columns, rows = data.get(name, ([], []))
                    if not rows:
                        continue
                    column_lookup = {column["name"]: column for column in table["columns"]}
                    placeholders = ", ".join(["%s"] * len(columns))
                    column_sql = ", ".join(f"`{column}`" for column in columns)
                    sql = f"INSERT INTO `{name}` ({column_sql}) VALUES ({placeholders})"
                    converted = [
                        tuple(convert_value(column_lookup[column], value, iso_columns, name) for column, value in zip(columns, row))
                        for row in rows
                    ]
                    for start in range(0, len(converted), 500):
                        cursor.executemany(sql, converted[start:start + 500])
                    print(f"  拷贝 {name}: {len(converted)} 行")
                cursor.execute("SET FOREIGN_KEY_CHECKS=1")

        with connection.cursor() as cursor:
            for table in ordered:
                for statement in build_indexes(table):
                    cursor.execute(statement)
            print("索引创建完成")

            for table in ordered:
                for statement in build_foreign_keys(table, tables):
                    cursor.execute(statement)
            print("外键创建完成")

            for statement in TRIGGER_STATEMENTS:
                cursor.execute(statement)
            print(f"触发器创建完成：{len(TRIGGER_STATEMENTS)} 个")

        with connection.cursor() as cursor:
            for table in ordered:
                cursor.execute(f"SELECT COUNT(*) FROM `{table['name']}`")
                print(f"  校验 {table['name']}: {cursor.fetchone()[0]} 行")
    finally:
        connection.close()

    for name, reason in SKIP_INDEX_REASONS.items():
        print(f"跳过索引 {name}：{reason}")
    print("迁移完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
