"""Undo journal for workbench batch archives. No copies of document text or titles."""

import json
import os
import time


LIFETIME_SECONDS = 24 * 60 * 60


def init(conn):
    # Invalidate the *whole* receipt on any later change to the objects to be
    # restored, including same-second edits from another connection. A view
    # preference or readme mtime refresh is not a business change.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_archive_undo (
            kind TEXT NOT NULL,
            owner_id INTEGER NOT NULL,
            token TEXT NOT NULL,
            expires INTEGER NOT NULL,
            snapshot TEXT NOT NULL,
            PRIMARY KEY (kind, owner_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_archive_token ON task_archive_undo(token)")
    for table in ("tasks", "schedules"):
        columns = [r[1] for r in conn.execute("PRAGMA table_info(" + table + ")")
                   if r[1] not in ("is_collapsed", "readme_mtime")]
        for operation in ("UPDATE", "DELETE"):
            changed = ""
            if operation == "UPDATE":
                checks = " OR ".join('OLD."{0}" IS NOT NEW."{0}"'.format(c) for c in columns)
                changed = (f"WHEN EXISTS (SELECT 1 FROM task_archive_undo "
                           f"WHERE kind='{table}' AND owner_id=OLD.id) AND ({checks})")
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS invalidate_archive_{table}_{operation}
                AFTER {operation} ON {table} {changed}
                BEGIN
                    DELETE FROM task_archive_undo WHERE token = (
                        SELECT token FROM task_archive_undo WHERE kind='{table}' AND owner_id=OLD.id
                    );
                END
            """)


def capture(conn, task):
    """The existing status synchronizer touches exactly these pending schedules."""
    result = [("tasks", task["id"], json.dumps(
        {k: task[k] for k in ("status", "completed_at", "folder_rel_path")}, ensure_ascii=False))]
    for row in conn.execute("SELECT id, status, auto_completed_by_task FROM schedules "
                            "WHERE task_id=? AND is_deleted=0 AND status='pending'", (task["id"],)):
        result.append(("schedules", row["id"], json.dumps(list(row)[1:])))
    return result


def record(conn, snapshots):
    if not snapshots:
        return {}
    now = int(time.time())
    expires = now + LIFETIME_SECONDS
    token = os.urandom(24).hex()
    conn.execute("DELETE FROM task_archive_undo WHERE expires <= ?", (now,))
    conn.executemany("INSERT INTO task_archive_undo(kind,owner_id,token,expires,snapshot) VALUES (?,?,?,?,?)",
                     ((kind, ident, token, expires, value) for kind, ident, value in snapshots))
    return {"undo_token": token, "undo_expires": expires}


def take(conn, token):
    """Caller owns one BEGIN IMMEDIATE transaction; rollback also restores the receipt."""
    tasks, schedules = {}, {}
    for row in conn.execute("SELECT kind,owner_id,snapshot FROM task_archive_undo "
                            "WHERE token=? AND expires>? ORDER BY owner_id", (token, int(time.time()))):
        target = tasks if row["kind"] == "tasks" else schedules
        target[row["owner_id"]] = json.loads(row["snapshot"])
    if tasks:
        conn.execute("DELETE FROM task_archive_undo WHERE token=?", (token,))
    return tasks, schedules
