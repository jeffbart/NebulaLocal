"""Migrate a restored NebulaFTP SQL Server database to Nebula Local SQLite.

The source database is read-only from this tool's point of view.  The output is
created from scratch and atomically renamed only after all validation succeeds.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pyodbc

from database import initialize


def epoch(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def connect_sql_server(server: str, database: str) -> pyodbc.Connection:
    connection_string = (
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={server};DATABASE={database};"
        "Trusted_Connection=yes;Encrypt=Optional;"
    )
    return pyodbc.connect(connection_string, autocommit=False)


def migrate(source: pyodbc.Connection, destination: Path) -> dict[str, int]:
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".migrating")
    if temporary.exists():
        temporary.unlink()

    target = sqlite3.connect(temporary)
    try:
        target.execute("PRAGMA foreign_keys = ON")
        target.execute("PRAGMA journal_mode = DELETE")
        initialize(target)

        cursor = source.cursor()
        users = cursor.execute(
            """
            SELECT user_id, login, password_hash, created_at, updated_at
            FROM nebula.users WHERE enabled = 1 ORDER BY user_id
            """
        ).fetchall()
        target.executemany(
            """
            INSERT INTO users(login, password, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            [(row.login, row.password_hash, epoch(row.created_at), epoch(row.updated_at)) for row in users],
        )

        permissions = cursor.execute(
            """
            SELECT u.login, p.virtual_path, p.readable, p.writable
            FROM nebula.permissions p
            JOIN nebula.users u ON u.user_id = p.user_id
            WHERE u.enabled = 1
            ORDER BY p.permission_id
            """
        ).fetchall()
        target.executemany(
            """
            INSERT INTO permissions(user_login, path, readable, writable)
            VALUES (?, ?, ?, ?)
            """,
            [(row.login, row.virtual_path, int(row.readable), int(row.writable)) for row in permissions],
        )

        nodes = cursor.execute(
            """
            SELECT node_id, node_type, name, parent_path, size_bytes, status,
                   local_path, obfuscated_id, created_at, modified_at, uploaded_at
            FROM nebula.nodes ORDER BY node_id
            """
        ).fetchall()
        target.executemany(
            """
            INSERT INTO nodes(
                id, type, name, parent, size, ctime, mtime, status, local_path,
                uploaded_at, obfuscated_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row.node_id,
                    row.node_type,
                    row.name,
                    row.parent_path,
                    row.size_bytes,
                    epoch(row.created_at),
                    epoch(row.modified_at),
                    row.status,
                    row.local_path,
                    epoch(row.uploaded_at),
                    str(row.obfuscated_id) if row.obfuscated_id else None,
                )
                for row in nodes
            ],
        )

        parts = cursor.execute(
            """
            SELECT part_id, node_id, part_number, telegram_file_id,
                   telegram_message_id, size_bytes, chunk_name
            FROM nebula.file_parts ORDER BY part_id
            """
        ).fetchall()
        target.executemany(
            """
            INSERT INTO file_parts(
                id, node_id, part_id, tg_file, tg_message, file_size, chunk_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row.part_id,
                    row.node_id,
                    row.part_number,
                    row.telegram_file_id,
                    row.telegram_message_id,
                    row.size_bytes,
                    row.chunk_name,
                )
                for row in parts
            ],
        )
        target.commit()

        counts = {
            "users": len(users),
            "permissions": len(permissions),
            "nodes": len(nodes),
            "file_parts": len(parts),
        }
        for table, expected in counts.items():
            actual = target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if actual != expected:
                raise RuntimeError(f"{table}: expected {expected} rows, wrote {actual}")
        violations = target.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"foreign-key violations: {violations[:5]}")
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("SQLite integrity_check failed")
        target.close()
        target = None

        if destination.exists():
            destination.unlink()
        os.replace(temporary, destination)
        return counts
    except Exception:
        if target is not None:
            target.close()
        if temporary.exists():
            temporary.unlink()
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", default=".")
    parser.add_argument("--database", default="NebulaFTP_Migration")
    parser.add_argument("--output", type=Path, default=Path("data/nebula.db"))
    args = parser.parse_args()
    with connect_sql_server(args.server, args.database) as source:
        counts = migrate(source, args.output)
    print("Migration completed:", ", ".join(f"{key}={value}" for key, value in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
