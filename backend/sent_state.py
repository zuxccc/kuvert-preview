"""Durable Sent-copy state, separate from SMTP delivery and physical IMAP rows."""


class SentState:
    def __init__(self, store):
        self.store = store
        with store.lock, store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS sent_persistence (
                account_id TEXT NOT NULL, request_id TEXT NOT NULL,
                state TEXT NOT NULL, reason_code TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                folder TEXT, uidvalidity TEXT, uid TEXT,
                PRIMARY KEY(account_id,request_id))""")
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(sent_persistence)")}
            if "auto_enrolled" not in columns:
                store.db.execute(
                    "ALTER TABLE sent_persistence ADD COLUMN auto_enrolled INTEGER NOT NULL DEFAULT 0"
                )
            if "job_state" not in columns:
                store.db.execute(
                    "ALTER TABLE sent_persistence ADD COLUMN job_state TEXT NOT NULL DEFAULT 'none'"
                )
            store.db.execute("""CREATE INDEX IF NOT EXISTS automatic_sent_jobs
                ON sent_persistence(account_id,job_state) WHERE auto_enrolled=1""")
            # A crash cannot establish that an APPEND was not applied.
            store.db.execute(
                "UPDATE sent_persistence SET state='uncertain',reason_code='append_interrupted' WHERE state='persisting'"
            )

            # Only interrupted enrolled work is recoverable. Failed/unknown
            # operations never silently re-enter the write queue.
            store.db.execute("""UPDATE sent_persistence SET job_state=CASE
                WHEN state='persisted' THEN 'done'
                WHEN state='pending' AND attempt_count=0 THEN 'pending'
                ELSE 'stopped' END
                WHERE auto_enrolled=1 AND job_state='probing'""")

    def enroll(self, account_id, request_id):
        # Caller owns the Outbox reservation transaction. Old rows default to
        # auto_enrolled=0 and are never enrolled by a startup sweep.
        self.store.db.execute(
            """INSERT INTO sent_persistence
            (account_id,request_id,state,reason_code,auto_enrolled,job_state)
            VALUES(?,?,'pending','not_attempted',1,'reserved')""",
            (account_id, request_id),
        )

    def get(self, account_id, request_id):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT * FROM sent_persistence WHERE account_id=? AND request_id=?", (account_id, request_id)
            ).fetchone()
            return dict(row) if row else None

    def ensure(self, row):
        with self.store.lock, self.store.db:
            self.store.db.execute(
                "INSERT OR IGNORE INTO sent_persistence (account_id,request_id,state,reason_code,attempt_count,folder,uidvalidity,uid) VALUES(?,?,?,?,0,NULL,NULL,NULL)",
                (
                    row["account_id"],
                    row["request_id"],
                    "persisted" if row["reconciled"] else "pending",
                    "sent_observed" if row["reconciled"] else "not_attempted",
                ),
            )
        return self.get(row["account_id"], row["request_id"])

    def claim(self, account_id, request_id, retry_rejected=False):
        with self.store.lock, self.store.db:
            cursor = self.store.db.execute(
                "UPDATE sent_persistence SET state='persisting',reason_code='append_in_flight',attempt_count=attempt_count+1 "
                "WHERE account_id=? AND request_id=? AND state IN ('pending','failed') "
                "AND (attempt_count=0 OR (? AND state='failed' AND reason_code='append_rejected'))",
                (account_id, request_id, retry_rejected),
            )
            return cursor.rowcount == 1

    def mark(self, account_id, request_id, state, reason, folder=None, uidvalidity=None, uid=None):
        with self.store.lock, self.store.db:
            guard = ""
            if state != "persisted":
                guard += " AND state!='persisted'"
            if state in ("pending", "failed") and reason != "append_rejected":
                guard += " AND state NOT IN ('persisting','uncertain')"
            self.store.db.execute(
                "UPDATE sent_persistence SET state=?,reason_code=?,folder=COALESCE(?,folder),"
                "uidvalidity=COALESCE(?,uidvalidity),uid=COALESCE(?,uid) WHERE account_id=? AND request_id=?"
                + guard,
                (state, reason, folder, uidvalidity, uid, account_id, request_id),
            )
        return self.get(account_id, request_id)

    def fields(self, row):
        value = self.get(row["account_id"], row["request_id"])
        status = value["state"] if value else "persisted" if row["reconciled"] else "pending"
        if row["status"] != "accepted":
            status = "not_applicable"
        return {
            "sent_persistence": "pending" if status == "persisting" else status,
            "sent_reason_code": value["reason_code"] if value else "not_attempted",
            "sent_attempt_count": value["attempt_count"] if value else 0,
            "sent_automatic": bool(value and value["auto_enrolled"]),
            "sent_job_state": value["job_state"] if value else "none",
        }
