# -*- coding: utf-8 -*-
"""outlook_web/db_compat.py 的单元测试。

这些用例默认只覆盖 SQLite 通路与纯字符串翻译，不访问网络、不连接 MySQL，
因此可以在任何环境（含 CI）安全运行。
"""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from outlook_web import db_compat


_MYSQL_ENV_KEYS = (
    "DB_BACKEND",
    "DATABASE_BACKEND",
    "DATABASE_URL",
    "MYSQL_URL",
    "MYSQL_HOST",
    "MYSQL_PORT",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
    "MYSQL_DATABASE",
    "MYSQL_CHARSET",
)


class _EnvIsolatedTestCase(unittest.TestCase):
    """把 MySQL 相关环境变量清空，避免本机 .env.local 影响断言。"""

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in _MYSQL_ENV_KEYS}
        for key in _MYSQL_ENV_KEYS:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ParseDatabaseUrlTests(unittest.TestCase):
    def test_parses_user_password_host_port_database(self):
        config = db_compat.parse_database_url("mysql://user:p%40ss@db.example.com:3307/maildb")
        self.assertIsNotNone(config)
        self.assertEqual(config["user"], "user")
        self.assertEqual(config["password"], "p@ss")
        self.assertEqual(config["host"], "db.example.com")
        self.assertEqual(config["port"], 3307)
        self.assertEqual(config["database"], "maildb")

    def test_uses_default_port_and_default_database(self):
        config = db_compat.parse_database_url("mysql://u:p@127.0.0.1")
        self.assertIsNotNone(config)
        self.assertEqual(config["port"], 3306)
        self.assertEqual(config["database"], "outlookdb")
        self.assertEqual(config["charset"], "utf8mb4")

    def test_accepts_mysql_driver_suffix(self):
        config = db_compat.parse_database_url("mysql+pymysql://u:p@h:3307/db")
        self.assertIsNotNone(config)
        self.assertEqual(config["port"], 3307)
        self.assertEqual(config["database"], "db")

    def test_rejects_non_mysql_scheme(self):
        self.assertIsNone(db_compat.parse_database_url("postgres://a:b@localhost:5432/db"))
        self.assertIsNone(db_compat.parse_database_url(""))


class MysqlConfigTests(_EnvIsolatedTestCase):
    def test_disabled_without_backend_env(self):
        self.assertIsNone(db_compat.mysql_config())
        self.assertFalse(db_compat.mysql_enabled())
        self.assertEqual(db_compat.describe_backend(), "sqlite")

    def test_enabled_by_db_backend_env(self):
        os.environ.update(
            DB_BACKEND="mysql",
            MYSQL_HOST="10.0.0.5",
            MYSQL_PORT="3307",
            MYSQL_USER="outlook",
            MYSQL_PASSWORD="secret",
            MYSQL_DATABASE="outlookdb",
        )
        config = db_compat.mysql_config()
        self.assertIsNotNone(config)
        self.assertEqual(config["host"], "10.0.0.5")
        self.assertEqual(config["port"], 3307)
        self.assertEqual(config["user"], "outlook")
        self.assertEqual(config["database"], "outlookdb")
        self.assertTrue(db_compat.mysql_enabled())
        self.assertEqual(db_compat.describe_backend(), "mysql outlook@10.0.0.5:3307/outlookdb")

    def test_connection_url_wins_over_sqlite_backend(self):
        os.environ.update(DB_BACKEND="sqlite", MYSQL_URL="mysql://u:p@h:3306/db")
        self.assertTrue(db_compat.mysql_enabled())
        config = db_compat.mysql_config()
        self.assertEqual(config["host"], "h")
        self.assertEqual(config["database"], "db")

    def test_sqlite_backend_ignores_host_values(self):
        os.environ.update(DB_BACKEND="sqlite", MYSQL_HOST="10.0.0.5")
        self.assertIsNone(db_compat.mysql_config())


class TranslateSqlTests(unittest.TestCase):
    def test_insert_or_ignore_becomes_insert_ignore(self):
        self.assertEqual(
            db_compat.translate_sql("INSERT OR IGNORE INTO t (a) VALUES (?)"),
            "INSERT IGNORE INTO t (a) VALUES (?)",
        )

    def test_insert_or_replace_becomes_replace(self):
        self.assertEqual(
            db_compat.translate_sql("INSERT OR REPLACE INTO t (a) VALUES (?)"),
            "REPLACE INTO t (a) VALUES (?)",
        )

    def test_on_conflict_do_update_becomes_on_duplicate_key(self):
        translated = db_compat.translate_sql(
            "INSERT INTO t (a,b) VALUES (?,?) ON CONFLICT(a) DO UPDATE SET b = excluded.b"
        )
        self.assertEqual(translated, "INSERT INTO t (a,b) VALUES (?,?) ON DUPLICATE KEY UPDATE b = VALUES(b)")

    def test_cast_real_and_integer(self):
        translated = db_compat.translate_sql("SELECT CAST(x AS REAL), CAST(y AS INTEGER) FROM t")
        self.assertEqual(translated, "SELECT (x + 0.0), CAST(y AS SIGNED) FROM t")

    def test_settings_key_column_is_quoted(self):
        translated = db_compat.translate_sql("UPDATE settings SET value = ? WHERE key = ?")
        self.assertEqual(translated, "UPDATE settings SET value = ? WHERE `key` = ?")

    def test_julianday_and_collate_nocase(self):
        self.assertEqual(
            db_compat.translate_sql("SELECT julianday('now')"),
            "SELECT (UNIX_TIMESTAMP()/86400.0 + 2440587.5)",
        )
        self.assertEqual(
            db_compat.translate_sql("SELECT a FROM t WHERE b = ? COLLATE NOCASE"),
            "SELECT a FROM t WHERE b = ? ",
        )

    def test_begin_immediate_becomes_start_transaction(self):
        self.assertEqual(db_compat.translate_sql("BEGIN IMMEDIATE"), "START TRANSACTION")

    def test_strftime_seconds_to_unix_timestamp(self):
        translated = db_compat.translate_sql(
            "SELECT COALESCE(CAST(strftime('%s',l.created_at) AS REAL),0) AS updated_at FROM t l"
        )
        self.assertEqual(
            translated,
            "SELECT COALESCE((UNIX_TIMESTAMP(l.created_at) + 0.0),0) AS updated_at FROM t l",
        )

    def test_strftime_datetime_format_uses_mysql_specifiers(self):
        translated = db_compat.translate_sql("SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) FROM t")
        self.assertIn("%i", translated)
        self.assertNotIn("%M", translated)

    def test_sqlite_specific_syntax_untouched_when_not_needed(self):
        sql = "SELECT id, email FROM accounts WHERE group_id = ?"
        self.assertEqual(db_compat.translate_sql(sql), sql)


class RenderSqlTimeTests(unittest.TestCase):
    def test_datetime_now_with_month_modifier(self):
        translated = db_compat.render_sql(
            "DELETE FROM account_refresh_logs WHERE created_at < datetime('now', '-6 months')", ()
        )
        self.assertEqual(
            translated,
            "DELETE FROM account_refresh_logs WHERE created_at < DATE_ADD(UTC_TIMESTAMP(), INTERVAL -6 MONTH)",
        )

    def test_datetime_now_with_day_and_hour_modifiers(self):
        self.assertEqual(
            db_compat.render_sql("SELECT datetime('now','-7 days')", ()),
            "SELECT DATE_ADD(UTC_TIMESTAMP(), INTERVAL -7 DAY)",
        )
        self.assertEqual(
            db_compat.render_sql("SELECT datetime('now','+1 hours')", ()),
            "SELECT DATE_ADD(UTC_TIMESTAMP(), INTERVAL +1 HOUR)",
        )

    def test_unsupported_modifier_raises_clear_error(self):
        with self.assertRaises(ValueError) as ctx:
            db_compat.render_sql("SELECT datetime('now','start of day')", ())
        self.assertIn("start of day", str(ctx.exception))


class MysqlErrorTranslationTests(unittest.TestCase):
    """pymysql 异常要映射成 sqlite3 异常，业务层既有 except 分支才能继续生效。"""

    def test_duplicate_entry_maps_to_integrity_error(self):
        translated = db_compat._translate_mysql_error(Exception(1062, "Duplicate entry 'a@b' for key 'ux_accounts_email'"))
        self.assertIsInstance(translated, sqlite3.IntegrityError)

    def test_foreign_key_violation_maps_to_integrity_error(self):
        translated = db_compat._translate_mysql_error(Exception(1451, "Cannot delete or update a parent row"))
        self.assertIsInstance(translated, sqlite3.IntegrityError)

    def test_lock_wait_timeout_maps_to_locked_operational_error(self):
        translated = db_compat._translate_mysql_error(Exception(1205, "Lock wait timeout exceeded"))
        self.assertIsInstance(translated, sqlite3.OperationalError)
        self.assertIn("database is locked", str(translated))

    def test_unknown_code_maps_to_operational_error(self):
        translated = db_compat._translate_mysql_error(Exception(9999, "boom"))
        self.assertIsInstance(translated, sqlite3.OperationalError)
        self.assertNotIsInstance(translated, sqlite3.IntegrityError)


class TableExistsTests(unittest.TestCase):
    def test_sqlite_branch_uses_sqlite_master(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        self.assertTrue(db_compat.table_exists(connection, "settings"))
        self.assertFalse(db_compat.table_exists(connection, "no_such_table"))


class ConnectFallbackTests(_EnvIsolatedTestCase):
    def test_falls_back_to_sqlite_when_mysql_not_configured(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "sample.db"
            connection = db_compat.connect(str(db_path))
            try:
                connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
                connection.execute("INSERT INTO t (name) VALUES (?)", ("alpha",))
                connection.commit()
                self.assertIsInstance(connection, sqlite3.Connection)
                # SQLite 通路保持 sqlite3 语义：调用方自行设置 row_factory
                connection.row_factory = sqlite3.Row
                rows = connection.execute("SELECT name FROM t").fetchall()
                self.assertEqual(rows[0]["name"], "alpha")
            finally:
                # Windows 上必须先关闭连接，否则临时目录无法删除
                connection.close()


if __name__ == "__main__":
    unittest.main()
