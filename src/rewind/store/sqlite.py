import json
import os
import secrets
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import zstandard

from ..canonical import digest, dumps
from .base import Run, Step, TraceStore

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
STEP_COLS = list(Step.model_fields)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@lru_cache(maxsize=8)
def _git_sha(cwd):
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5
        )
        return out.stdout.strip() or None if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


class SQLiteStore(TraceStore):
    def __init__(self, root=".rewind"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conns = []
        self._conn().executescript(SCHEMA)

    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.root / "trace.db", timeout=30, isolation_level=None,
                                check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            self._conns.append(c)
        return c

    @contextmanager
    def transaction(self):
        """Group writes into one commit. Nested use joins the outer transaction."""
        c = self._conn()
        if c.in_transaction:
            yield
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def close(self):
        for c in self._conns:
            c.close()
        self._conns.clear()
        self._local = threading.local()

    # runs

    def create_run(self, id=None, mode="record", parent_run_id=None, tags=None, spec=None):
        run = Run(
            id=id or "run_" + secrets.token_hex(4),
            parent_run_id=parent_run_id,
            created_at=now_iso(),
            mode=mode,
            git_sha=_git_sha(os.getcwd()),
            tags=tags or {},
            spec=spec or {},
        )
        self._conn().execute(
            "INSERT INTO runs (id, parent_run_id, created_at, status, mode, git_sha, tags, spec)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (run.id, run.parent_run_id, run.created_at, run.status, run.mode, run.git_sha,
             json.dumps(run.tags), json.dumps(run.spec)),
        )
        return run

    @staticmethod
    def _run(row):
        d = dict(row)
        d["tags"] = json.loads(d["tags"])
        d["spec"] = json.loads(d["spec"])
        return Run(**d)

    def get_run(self, run_id):
        row = self._conn().execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def resolve(self, ref):
        """Full id or unique prefix -> Run."""
        run = self.get_run(ref)
        if run:
            return run
        rows = self._conn().execute(
            "SELECT * FROM runs WHERE id LIKE ? ESCAPE '\\'",
            (ref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
        ).fetchall()
        if len(rows) != 1:
            raise KeyError(f"no run matching {ref!r}" if not rows else f"{ref!r} is ambiguous")
        return self._run(rows[0])

    def list_runs(self, tags=None, status=None, limit=None):
        rows = self._conn().execute("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC")
        out = []
        for row in rows:
            run = self._run(row)
            if status and run.status != status:
                continue
            if tags and any(run.tags.get(k) != v for k, v in tags.items()):
                continue
            out.append(run)
            if limit and len(out) >= limit:
                break
        return out

    def update_run(self, run_id, **fields):
        for key in ("tags", "spec"):
            if key in fields:
                fields[key] = json.dumps(fields[key])
        sets = ", ".join(f"{k}=?" for k in fields)
        self._conn().execute(f"UPDATE runs SET {sets} WHERE id=?", (*fields.values(), run_id))

    def finish_run(self, run_id, status):
        """Close a run unless it already ended (a diverged run stays diverged)."""
        self._conn().execute(
            "UPDATE runs SET status=? WHERE id=? AND status='running'", (status, run_id)
        )

    def gc(self, older_than_s=3600):
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_s)).isoformat(
            timespec="milliseconds")
        cur = self._conn().execute(
            "UPDATE runs SET status='error' WHERE status='running' AND created_at < ?", (cutoff,)
        )
        return cur.rowcount

    # steps

    def append_step(self, run_id, lane="main", **fields):
        c = self._conn()
        with self.transaction():
            top = c.execute(
                "SELECT MAX(seq) FROM steps WHERE run_id=? AND lane=?", (run_id, lane)
            ).fetchone()[0]
            if top is None:
                cur = c.execute(
                    "SELECT pos FROM cursors WHERE run_id=? AND lane=?", (run_id, lane)
                ).fetchone()
                seq = cur[0] if cur else 0
            else:
                seq = top + 1
            fields.setdefault("started_at", now_iso())
            step = Step(run_id=run_id, lane=lane, seq=seq, **fields)
            c.execute(
                f"INSERT INTO steps ({', '.join(STEP_COLS)}) VALUES ({', '.join('?' * len(STEP_COLS))})",
                tuple(getattr(step, k) for k in STEP_COLS),
            )
        return step

    def _own_steps(self, run_id, lane):
        rows = self._conn().execute(
            "SELECT * FROM steps WHERE run_id=? AND lane=? ORDER BY seq", (run_id, lane)
        )
        return [Step(**dict(r)) for r in rows]

    def lane_steps(self, run_id, lane="main"):
        """Steps of one lane with fork ancestry resolved."""
        run = self.get_run(run_id)
        own = self._own_steps(run_id, lane)
        if run is None or not run.parent_run_id:
            return own
        pos, _ = self.get_cursor(run_id, lane)
        inherited = [
            s.model_copy(update={"source": "replayed"})
            for s in self.lane_steps(run.parent_run_id, lane)[:pos]
        ]
        return inherited + own

    def lanes(self, run_id):
        c = self._conn()
        names = {r[0] for r in c.execute("SELECT DISTINCT lane FROM steps WHERE run_id=?", (run_id,))}
        names |= {r[0] for r in c.execute("SELECT lane FROM cursors WHERE run_id=?", (run_id,))}
        return sorted(names, key=lambda n: (n != "main", n))

    def iter_steps(self, run_id):
        for lane in self.lanes(run_id):
            yield from self.lane_steps(run_id, lane)

    def get_step(self, run_id, lane, seq):
        """One step by position, following fork ancestry without loading the whole lane."""
        source = "live"
        while run_id:
            row = self._conn().execute(
                "SELECT * FROM steps WHERE run_id=? AND lane=? AND seq=?", (run_id, lane, seq)
            ).fetchone()
            if row:
                step = Step(**dict(row))
                return step if source == "live" else step.model_copy(update={"source": source})
            run = self.get_run(run_id)
            if run is None or not run.parent_run_id or seq >= self.get_cursor(run_id, lane)[0]:
                return None
            run_id, source = run.parent_run_id, "replayed"
        return None

    def get_cursor(self, run_id, lane):
        row = self._conn().execute(
            "SELECT pos, live FROM cursors WHERE run_id=? AND lane=?", (run_id, lane)
        ).fetchone()
        return (row[0], bool(row[1])) if row else (0, False)

    def set_cursor(self, run_id, lane, pos, live=False):
        self._conn().execute(
            "INSERT INTO cursors (run_id, lane, pos, live) VALUES (?,?,?,?)"
            " ON CONFLICT(run_id, lane) DO UPDATE SET pos=excluded.pos, live=excluded.live",
            (run_id, lane, pos, int(live)),
        )

    # blobs

    def put_blob(self, data):
        sha = digest(data)
        c = self._conn()
        if c.execute("SELECT 1 FROM blobs WHERE sha=?", (sha,)).fetchone() is None:
            c.execute(
                "INSERT OR IGNORE INTO blobs (sha, data) VALUES (?,?)",
                (sha, zstandard.ZstdCompressor(level=3).compress(data)),
            )
        return sha

    def get_blob(self, sha):
        row = self._conn().execute("SELECT data FROM blobs WHERE sha=?", (sha,)).fetchone()
        if row is None:
            # Stores written before blobs moved into the database kept one file per blob.
            packed = (self.root / "blobs" / sha[:2] / sha[2:]).read_bytes()
        else:
            packed = row[0]
        return zstandard.ZstdDecompressor().decompress(packed)

    def blob_bytes(self):
        return self._conn().execute("SELECT COALESCE(SUM(LENGTH(data)), 0) FROM blobs").fetchone()[0]

    def put_json(self, obj):
        return self.put_blob(dumps(obj))

    def get_json(self, sha):
        return json.loads(self.get_blob(sha)) if sha else None

    # config

    def kv_get(self, key, default=None):
        row = self._conn().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def kv_set(self, key, value):
        if value is None:
            self._conn().execute("DELETE FROM kv WHERE key=?", (key,))
        else:
            self._conn().execute(
                "INSERT INTO kv (key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
