"""SQLite run history, human approvals, and local execution records."""

import hashlib
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

REQUIRED_ROLE = {
    "purchase_order": "procurement", "qa_alert": "qa_manager",
    "hplc_retest": "qc_supervisor", "data_correction": "qc_supervisor",
    "formulation_review": "rnd_lead",
}
ACTION_TYPES = frozenset(REQUIRED_ROLE)
# E-mails may only go to internal mailboxes; the model cannot pick an outside address.
ALLOWED_EMAIL_DOMAIN = "@pharmapilot.local"
PAYLOAD_TYPES = {
    "purchase_order": {
        "material_id": int, "material_name": str, "quantity": float, "unit": str,
        "supplier_id": (int, type(None)), "supplier_name": (str, type(None)), "reason": str,
    },
    "qa_alert": {
        "study_id": int, "test_name": str, "finding": str, "value": (int, float, type(None)),
        "limit": str, "email_to": str, "subject": str, "body": str,
    },
    "hplc_retest": {"hplc_run_id": (int, type(None)), "study_id": int,
                    "test_name": str, "reason": str},
    "data_correction": {"file": str, "row": int, "issue": str},
    "formulation_review": {"product_id": int, "material_id": int, "proposed_pct": float,
                           "evidence_status": str, "summary": str},
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    path TEXT NOT NULL, created_at TEXT NOT NULL, processed_at TEXT,
    run_id INTEGER REFERENCES runs(id)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, goal TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('ui','daily','cli','replay')),
    file_id INTEGER REFERENCES files(id), status TEXT NOT NULL DEFAULT 'running'
        CHECK(status IN ('running','done','failed','stopped')),
    final_text TEXT, usage TEXT, cost_usd REAL, created_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL CHECK(kind IN ('model','tool','error')), name TEXT NOT NULL,
    input TEXT, output TEXT, ms INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
    action_type TEXT NOT NULL, title TEXT NOT NULL, payload TEXT NOT NULL,
    rationale TEXT NOT NULL, evidence TEXT NOT NULL, required_role TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','approved','rejected','executing','executed','failed')),
    created_at TEXT NOT NULL, decided_by TEXT, decided_role TEXT, decided_at TEXT, note TEXT,
    executed_at TEXT, execution_result TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, event TEXT NOT NULL,
    detail TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY, action_id INTEGER NOT NULL UNIQUE REFERENCES actions(id),
    po_number TEXT NOT NULL UNIQUE, material_id INTEGER NOT NULL, material_name TEXT NOT NULL,
    quantity REAL NOT NULL, unit TEXT NOT NULL, supplier_id INTEGER, supplier_name TEXT,
    reason TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, action_id INTEGER NOT NULL REFERENCES actions(id),
    to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sent','failed')),
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    """Return a sortable ISO timestamp with an explicit UTC offset."""
    return datetime.now(timezone.utc).isoformat()


def encode(value: object) -> str:
    """Serialize a JSON-compatible value and reject non-finite numbers."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def decoded(row: sqlite3.Row, *fields: str) -> dict:
    """Convert a row to a dict and decode the designated JSON columns."""
    result = dict(row)
    for field in fields:
        if result[field] is not None:
            result[field] = json.loads(result[field])
    return result


def connect(path: str | Path) -> sqlite3.Connection:
    """Open or initialize the application database with foreign keys enabled."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        return conn
    except BaseException:
        conn.close()
        raise


def start_run(conn: sqlite3.Connection, goal: str, source: str, file_id: int | None = None) -> int:
    """Create a running record and return its ID."""
    if source not in ("ui", "daily", "cli", "replay"):
        raise ValueError("invalid run source")
    with conn:
        return conn.execute(
            "INSERT INTO runs(goal,source,file_id,created_at) VALUES (?,?,?,?)",
            (goal, source, file_id, utc_now()),
        ).lastrowid


def log_step(conn: sqlite3.Connection, run_id: int, kind: str, name: str,
             input: dict | None, output: dict | None, ms: int) -> int:
    """Append a model, tool, or error step."""
    if kind not in ("model", "tool", "error"):
        raise ValueError("invalid step kind")
    with conn:
        return conn.execute(
            "INSERT INTO steps(run_id,kind,name,input,output,ms,created_at) VALUES (?,?,?,?,?,?,?)",
            (run_id, kind, name, encode(input), encode(output), ms, utc_now()),
        ).lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, status: str,
               final_text: str, usage: dict, cost_usd: float) -> None:
    """Persist a run's final status and model usage."""
    if status not in ("done", "failed", "stopped"):
        raise ValueError("invalid final run status")
    with conn:
        cursor = conn.execute(
            "UPDATE runs SET status=?,final_text=?,usage=?,cost_usd=?,finished_at=? WHERE id=?",
            (status, final_text, encode(usage), cost_usd, utc_now(), run_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"run not found: {run_id}")


def get_run(conn: sqlite3.Connection, run_id: int) -> dict:
    """Return one run with its steps and proposed actions."""
    row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"run not found: {run_id}")
    result = decoded(row, "usage")
    result["steps"] = [decoded(step, "input", "output") for step in conn.execute(
        "SELECT * FROM steps WHERE run_id=? ORDER BY id", (run_id,)
    )]
    result["actions"] = [decoded(action, "payload", "evidence", "execution_result")
                         for action in conn.execute(
                             "SELECT * FROM actions WHERE run_id=? ORDER BY id", (run_id,)
                         )]
    return result


def list_runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    """List recent runs with decoded usage."""
    return [decoded(row, "usage") for row in conn.execute(
        "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
    )]


def validate_payload(action_type: str, payload: dict) -> None:
    """Reject malformed LLM-proposed actions before they reach the queue."""
    if action_type not in ACTION_TYPES:
        raise ValueError("invalid action type")
    types = PAYLOAD_TYPES[action_type]
    if not isinstance(payload, dict) or payload.keys() != types.keys():
        raise ValueError("action payload keys do not match the contract")
    for key, expected in types.items():
        value = payload[key]
        allowed = (int, float) if expected is float else expected
        if not isinstance(allowed, tuple):
            allowed = (allowed,)
        if type(value) not in allowed:
            raise ValueError(f"invalid type for payload field {key}")
        if float in allowed and type(value) in (int, float):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError(f"non-finite payload field {key}")
    if action_type == "purchase_order" and payload["quantity"] <= 0:
        raise ValueError("quantity must be positive")
    if action_type == "qa_alert" and payload["finding"] not in ("OOS", "OOT", "TREND"):
        raise ValueError("invalid QA finding")
    if action_type == "qa_alert" and not (
        payload["email_to"].lower().endswith(ALLOWED_EMAIL_DOMAIN) and payload["email_to"].count("@") == 1
    ):
        raise ValueError(f"email_to must be an internal {ALLOWED_EMAIL_DOMAIN} address")


def propose_action(conn: sqlite3.Connection, run_id: int, action_type: str, title: str,
                   payload: dict, rationale: str, evidence: list[str]) -> int:
    """Persist a validated proposal with a server-selected approver role."""
    validate_payload(action_type, payload)
    if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
        raise ValueError("evidence must be a list of strings")
    with conn:
        # The same open request (same type + same payload) is never queued twice,
        # e.g. when a failed daily run is retried.
        existing = conn.execute(
            "SELECT id FROM actions WHERE action_type=? AND payload=? AND status IN ('pending','approved')",
            (action_type, encode(payload)),
        ).fetchone()
        if existing is not None:
            return existing["id"]
        return conn.execute(
            """INSERT INTO actions(run_id,action_type,title,payload,rationale,evidence,required_role,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, action_type, title, encode(payload), rationale, encode(evidence),
             REQUIRED_ROLE[action_type], utc_now()),
        ).lastrowid


def list_actions(conn: sqlite3.Connection, status: str | None = None) -> list[dict]:
    """Return actions in queue order, optionally filtered by status."""
    sql = "SELECT * FROM actions"
    params = ()
    if status is not None:
        sql += " WHERE status=?"
        params = (status,)
    return [decoded(row, "payload", "evidence", "execution_result")
            for row in conn.execute(sql + " ORDER BY id", params)]


def get_action(conn: sqlite3.Connection, action_id: int) -> dict:
    """Return one proposal and its decisions and execution result."""
    row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
    if row is None:
        raise ValueError(f"action not found: {action_id}")
    return decoded(row, "payload", "evidence", "execution_result")


def insert_audit(conn: sqlite3.Connection, actor: str, event: str, detail: dict) -> None:
    """Write an audit row in the enclosing transaction."""
    conn.execute("INSERT INTO audit_log(actor,event,detail,created_at) VALUES (?,?,?,?)",
                 (actor, event, encode(detail), utc_now()))


def audit(conn: sqlite3.Connection, actor: str, event: str, detail: dict) -> None:
    """Persist a standalone audit event."""
    with conn:
        insert_audit(conn, actor, event, detail)


def decide_action(conn: sqlite3.Connection, action_id: int, decision: str, user: str,
                  role: str, note: str | None = None) -> dict:
    """Record an authorized review once while the action is pending."""
    if decision not in ("approve", "reject"):
        raise ValueError("invalid decision")
    action = get_action(conn, action_id)
    if role not in (action["required_role"], "admin"):
        raise PermissionError("role cannot decide this action")
    status = "approved" if decision == "approve" else "rejected"
    with conn:
        cursor = conn.execute(
            """UPDATE actions SET status=?,decided_by=?,decided_role=?,decided_at=?,note=?
               WHERE id=? AND status='pending'""",
            (status, user, role, utc_now(), note, action_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("action is not pending")
        insert_audit(conn, user, status, {"action_id": action_id, "role": role, "note": note})
    return get_action(conn, action_id)


def queue_email(conn: sqlite3.Connection, action_id: int, to_addr: str,
                subject: str, body: str) -> None:
    """Queue an email for later delivery without using a network connection."""
    conn.execute(
        "INSERT INTO outbox(action_id,to_addr,subject,body,created_at) VALUES (?,?,?,?,?)",
        (action_id, to_addr, subject, body, utc_now()),
    )


def issue_purchase_order(conn: sqlite3.Connection, action: dict) -> dict:
    """Persist the order first, then attempt to queue its notification."""
    payload = action["payload"]
    with conn:
        # The claim is already committed. Take the write lock before assigning a sequence.
        conn.execute("BEGIN IMMEDIATE")
        sequence = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM purchase_orders").fetchone()[0]
        created_at = utc_now()
        number = f"PO-{created_at[:4]}-{sequence:04d}"
        conn.execute(
            """INSERT INTO purchase_orders(id,action_id,po_number,material_id,material_name,quantity,unit,
                                           supplier_id,supplier_name,reason,status,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,'ISSUED',?)""",
            (sequence, action["id"], number, payload["material_id"], payload["material_name"],
             payload["quantity"], payload["unit"], payload["supplier_id"], payload["supplier_name"],
             payload["reason"], created_at),
        )
    result = {"record": "ok", "po_number": number}
    try:
        with conn:
            queue_email(conn, action["id"], "procurement@pharmapilot.local", number,
                        f'{payload["material_name"]}: {payload["quantity"]} {payload["unit"]}')
        result["email"] = "queued"
    except sqlite3.Error as error:
        result["email"] = f"failed: {error}"
    return result


def execute_locally(conn: sqlite3.Connection, action: dict) -> dict:
    """Record the approved action in the application database."""
    kind = action["action_type"]
    payload = action["payload"]
    if kind == "purchase_order":
        return issue_purchase_order(conn, action)
    if kind == "qa_alert":
        queue_email(conn, action["id"], payload["email_to"], payload["subject"], payload["body"])
        return {"email": "queued"}
    queue_email(conn, action["id"], f'{action["required_role"]}@pharmapilot.local',
                action["title"], encode(payload))
    return {"task": "queued"}


def execute_action(conn: sqlite3.Connection, action_id: int, executors: dict | None = None) -> dict:
    """Claim an approved action once; injected handlers accept (conn, action)."""
    with conn:
        claim = conn.execute(
            "UPDATE actions SET status='executing' WHERE id=? AND status='approved'", (action_id,)
        )
    if claim.rowcount != 1:
        return {**get_action(conn, action_id), "already_handled": True}

    action = get_action(conn, action_id)
    try:
        with conn:
            if executors is None:
                result = execute_locally(conn, action)
            else:
                result = executors[action["action_type"]](conn, action)
            serialized = encode(result)
        status = "executed"
    except Exception as error:
        result = {"error": str(error)}
        serialized = encode(result)
        status = "failed"

    with conn:
        conn.execute(
            "UPDATE actions SET status=?,execution_result=?,executed_at=? WHERE id=?",
            (status, serialized, utc_now(), action_id),
        )
        insert_audit(conn, "executor", status, {"action_id": action_id, "result": result})
    return get_action(conn, action_id)


def register_file(conn: sqlite3.Connection, path: str | Path) -> dict:
    """Register an absolute path under the digest of its contents."""
    file = Path(path).resolve()
    with file.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    with conn:
        cursor = conn.execute(
            "INSERT INTO files(sha256,name,path,created_at) VALUES (?,?,?,?) ON CONFLICT(sha256) DO NOTHING",
            (digest, file.name, str(file), utc_now()),
        )
        row = conn.execute("SELECT id,name,path,processed_at FROM files WHERE sha256=?", (digest,)).fetchone()
        if row["processed_at"] is None and not Path(row["path"]).is_file():
            conn.execute("UPDATE files SET path=?,name=? WHERE id=?", (str(file), file.name, row["id"]))
    return {"file_id": row["id"], "sha256": digest, "name": file.name, "is_new": cursor.rowcount == 1}


def mark_file_processed(conn: sqlite3.Connection, file_id: int, run_id: int) -> None:
    """Link a file to the first run that completed its processing."""
    with conn:
        conn.execute(
            "UPDATE files SET processed_at=?,run_id=? WHERE id=? AND processed_at IS NULL",
            (utc_now(), run_id, file_id),
        )


def is_file_processed(conn: sqlite3.Connection, file_id: int) -> bool:
    """Return whether the registered file has a completed processing record."""
    row = conn.execute("SELECT processed_at FROM files WHERE id=?", (file_id,)).fetchone()
    return row is not None and row["processed_at"] is not None


def file_path_for(conn: sqlite3.Connection, file_id: int) -> str | None:
    """Resolve a registered file ID to its stored absolute path."""
    row = conn.execute("SELECT path FROM files WHERE id=?", (file_id,)).fetchone()
    return row["path"] if row else None


def list_files(conn: sqlite3.Connection) -> list[dict]:
    """List registered lab files (newest first) without exposing their paths."""
    rows = conn.execute(
        "SELECT id AS file_id, name, created_at, processed_at, run_id FROM files ORDER BY id DESC"
    ).fetchall()
    return [dict(row) for row in rows]
