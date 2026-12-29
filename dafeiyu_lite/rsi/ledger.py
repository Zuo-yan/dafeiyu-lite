"""事务型 SQLite Code-RSI 实验与激活账本（严格分离生成预算与激活计数，杜绝并发穿透）。

继承自 QQBridge 闭环修复（rsi-closure-fix-20261115）：
1. 所有候选、评测结果、元策略归因与正式激活统一落盘 SQLite，作为单一事实来源；
2. 正式激活在 `BEGIN IMMEDIATE` 事务内校验滚动 24 小时上限与重复哈希拦截；
3. 生成预算与已完成评估的最终晋级解耦，防止预算耗尽阻塞已验证证据的收口；
4. 回滚操作携带幂等键，状态机 `requested -> switched -> verifying -> verified | recovery_failed` 完整可审计。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
import threading
from typing import Any

from .models import CandidateRecord, CandidateState, MetaPolicy, RollbackOperation

DEFAULT_ACTIVATION_LIMIT = 4

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta_policies (
    policy_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    system_instructions TEXT NOT NULL,
    repair_instructions TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    model_id TEXT NOT NULL,
    meta_policy_id TEXT NOT NULL,
    status TEXT NOT NULL,
    accepted_candidate_id TEXT NOT NULL DEFAULT '',
    rounds_used INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    author_meta_policy_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    round_index INTEGER NOT NULL,
    patch_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    rationale TEXT NOT NULL,
    diff_text TEXT NOT NULL,
    changed_files_json TEXT NOT NULL,
    diff_lines INTEGER NOT NULL,
    eval_report_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidates_ticket_sha
    ON candidates(ticket_id, patch_sha256);

CREATE INDEX IF NOT EXISTS idx_candidates_meta
    ON candidates(author_meta_policy_id, state);

CREATE TABLE IF NOT EXISTS activations (
    activation_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    source TEXT NOT NULL,
    from_sha TEXT NOT NULL,
    to_sha TEXT NOT NULL,
    patch_sha256 TEXT NOT NULL,
    activated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activations_time
    ON activations(activated_at);

CREATE TABLE IF NOT EXISTS rollbacks (
    rollback_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    from_ref TEXT NOT NULL,
    to_ref TEXT NOT NULL,
    reason TEXT NOT NULL,
    state TEXT NOT NULL,
    verification_detail TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


class ActivationRejected(ValueError):
    """候选状态或滚动配额不允许上线。"""


class RsiLedger:
    """SQLite Code-RSI 事务账本。"""

    _SCHEMA_LOCK = threading.RLock()
    _INITIALIZED_DBS: set[Path] = set()

    def __init__(self, db_path: Path, *, max_activations_per_24h: int = DEFAULT_ACTIVATION_LIMIT) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_activations_per_24h = max(1, int(max_activations_per_24h))
        self._ensure_schema()

    @classmethod
    def clear_schema_cache(cls, db_path: Path | None = None) -> None:
        with cls._SCHEMA_LOCK:
            if db_path is None:
                cls._INITIALIZED_DBS.clear()
            else:
                cls._INITIALIZED_DBS.discard(Path(db_path).resolve())

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            if not readonly:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
            return conn
        except sqlite3.Error:
            conn.close()
            raise

    def _ensure_schema(self, *, force: bool = False) -> None:
        if not force:
            with self._SCHEMA_LOCK:
                if self.db_path in self._INITIALIZED_DBS:
                    try:
                        if self.db_path.is_file() and self.db_path.stat().st_size > 0:
                            return
                    except OSError:
                        pass
        self._init_db()

    def _init_db(self) -> None:
        with self._SCHEMA_LOCK:
            with closing(self._connect()) as conn:
                conn.executescript(_SCHEMA_SQL)
            self._INITIALIZED_DBS.add(self.db_path)

    def upsert_meta_policy(self, policy: MetaPolicy) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO meta_policies
                        (policy_id, version, name, system_instructions, repair_instructions, parent_id, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(policy_id) DO UPDATE SET
                        name=excluded.name,
                        status=excluded.status
                    """,
                    (
                        policy.policy_id,
                        policy.version,
                        policy.name,
                        policy.system_instructions,
                        policy.repair_instructions,
                        policy.parent_id,
                        policy.status,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def start_experiment(
        self,
        *,
        ticket_id: str,
        category: str,
        title: str,
        base_sha: str,
        model_id: str,
        meta_policy_id: str,
    ) -> str:
        exp_id = f"exp_{secrets.token_hex(6)}"
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO experiments
                        (experiment_id, ticket_id, category, title, base_sha, model_id, meta_policy_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                    """,
                    (exp_id, ticket_id, category, title, base_sha, model_id, meta_policy_id, now, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return exp_id

    def finish_experiment(
        self,
        *,
        experiment_id: str,
        status: str,
        accepted_candidate_id: str = "",
        rounds_used: int = 0,
        summary: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE experiments
                    SET status=?, accepted_candidate_id=?, rounds_used=?, summary_json=?, updated_at=?
                    WHERE experiment_id=?
                    """,
                    (
                        status,
                        accepted_candidate_id,
                        int(rounds_used),
                        json.dumps(summary or {}, ensure_ascii=False),
                        now,
                        experiment_id,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def has_rejected_patch_hash(self, ticket_id: str, patch_sha256: str) -> bool:
        """检查该任务下是否已拒绝或隔离过完全相同的补丁哈希（防死循环反复提出同一坏补丁）。"""
        if not patch_sha256:
            return False
        rejected_states = (
            str(CandidateState.REJECTED_GUARDRAIL),
            str(CandidateState.REJECTED_SYNTAX),
            str(CandidateState.REJECTED_TARGET),
            str(CandidateState.REJECTED_REGRESSION),
            str(CandidateState.REJECTED_HOLDOUT),
            str(CandidateState.REJECTED_BENCHMARK),
            str(CandidateState.QUARANTINED),
        )
        placeholders = ",".join("?" for _ in rejected_states)
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT 1 FROM candidates WHERE ticket_id=? AND patch_sha256=? AND state IN ({placeholders}) LIMIT 1",
                (ticket_id, patch_sha256, *rejected_states),
            ).fetchone()
            return row is not None

    @staticmethod
    def _insert_candidate(conn: sqlite3.Connection, record: CandidateRecord) -> None:
        conn.execute(
            """
            INSERT INTO candidates (
                candidate_id, experiment_id, ticket_id, author_meta_policy_id, model_id,
                round_index, patch_sha256, state, hypothesis, rationale, diff_text,
                changed_files_json, diff_lines, eval_report_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.candidate_id,
                record.experiment_id,
                record.ticket_id,
                record.author_meta_policy_id,
                record.model_id,
                record.round_index,
                record.patch_sha256,
                str(record.state),
                record.hypothesis,
                record.rationale,
                record.diff_text,
                json.dumps(list(record.changed_files), ensure_ascii=False),
                int(record.diff_lines),
                json.dumps(record.eval_report.to_dict() if record.eval_report else {}, ensure_ascii=False),
                record.created_at or time.time(),
            ),
        )

    def record_candidate(self, record: CandidateRecord) -> None:
        with closing(self._connect()) as conn:
            self._insert_candidate(conn, record)

    def quarantine_candidate(self, candidate_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE candidates SET state=? WHERE candidate_id=?",
                    (str(CandidateState.QUARANTINED), candidate_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def count_activations_last_24h(self, *, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else float(now)) - 86400.0
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM activations WHERE activated_at >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def has_activation(self, candidate_id: str) -> bool:
        with closing(self._connect()) as conn:
            return conn.execute("SELECT 1 FROM activations WHERE candidate_id=?", (candidate_id,)).fetchone() is not None

    def limited_activation_times(self) -> dict[tuple[str, str], float]:
        """启动时一次性读取有限审批的提交时间，按提案和实际补丁联合核对。"""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT candidate_id, patch_sha256, activated_at FROM activations WHERE source='limited'")
            return {(row["candidate_id"], row["patch_sha256"]): row["activated_at"] for row in rows}

    def unfinished_limited_rollbacks(self) -> list[RollbackOperation]:
        """仅取有限审批的人工撤回，排除高级实验和重启看门狗的记录。"""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT * FROM rollbacks WHERE idempotency_key GLOB 'limited_*'
                   AND state IN ('requested', 'switched', 'verifying') ORDER BY created_at"""
            )
            return [self._row_to_rollback(row) for row in rows]

    @contextmanager
    def activation(
        self,
        *,
        candidate_id: str,
        ticket_id: str,
        source: str,
        from_sha: str,
        to_sha: str,
        patch_sha256: str,
        now: float | None = None,
        evaluated: CandidateRecord | None = None,
    ) -> Iterator[str]:
        """共用一次写事务。有限审批只在测试结束后进入，文件复核失败时撤销本次入账。"""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ts = time.time() if now is None else float(now)
            count = conn.execute(
                "SELECT COUNT(*) FROM activations WHERE activated_at >= ?", (ts - 86400.0,)
            ).fetchone()[0]
            if count >= self.max_activations_per_24h:
                raise ActivationRejected(f"24h 激活限额已满 ({count}/{self.max_activations_per_24h})")
            if not patch_sha256 or conn.execute(
                "SELECT 1 FROM activations WHERE candidate_id=? OR patch_sha256=? LIMIT 1",
                (candidate_id, patch_sha256),
            ).fetchone():
                raise ActivationRejected("候选或补丁已激活，请勿重复应用")

            if evaluated is not None:
                report = evaluated.eval_report
                if (evaluated.candidate_id != candidate_id or not report or not report.accepted
                        or not report.guardrails.passed or not all(g.passed for g in report.gates)
                        or not any(g.name == "regression_suite" for g in report.gates)):
                    raise ActivationRejected("有限提案缺少已通过的回归评估")
                conn.execute(
                    """INSERT INTO experiments
                       (experiment_id, ticket_id, category, title, base_sha, model_id, meta_policy_id, status,
                        accepted_candidate_id, rounds_used, created_at, updated_at)
                       VALUES (?, ?, 'limited', ?, ?, ?, ?, 'accepted', ?, 1, ?, ?)""",
                    (evaluated.experiment_id, ticket_id, evaluated.hypothesis, from_sha, evaluated.model_id,
                     evaluated.author_meta_policy_id, candidate_id, ts, ts),
                )
                self._insert_candidate(conn, evaluated)

            row = conn.execute(
                "SELECT state, ticket_id, patch_sha256, eval_report_json FROM candidates WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            if not row or row["state"] != CandidateState.ACCEPTED:
                raise ActivationRejected("候选尚未通过评估，禁止激活")
            if (row["ticket_id"], row["patch_sha256"]) != (ticket_id, patch_sha256):
                raise ActivationRejected("候选与已验证补丁不一致")
            evidence = json.loads(row["eval_report_json"])
            if not evidence.get("accepted") or evidence.get("contract", {}).get("simulation", True):
                raise ActivationRejected("历史候选缺少真实基线证明或只通过模拟验证，需重新评估")
            act_id = f"act_{secrets.token_hex(6)}"
            conn.execute(
                """INSERT INTO activations
                   (activation_id, candidate_id, ticket_id, source, from_sha, to_sha, patch_sha256, activated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (act_id, candidate_id, ticket_id, source, from_sha, to_sha, patch_sha256, ts),
            )
            yield act_id

    def try_record_activation(
        self, *, candidate_id: str, ticket_id: str, source: str, from_sha: str, to_sha: str,
        patch_sha256: str, now: float | None = None,
    ) -> tuple[bool, str]:
        """高级实验在晋级前消耗一次激活预算，回滚不退回已消耗的预算。"""
        try:
            with self.activation(candidate_id=candidate_id, ticket_id=ticket_id, source=source,
                                 from_sha=from_sha, to_sha=to_sha, patch_sha256=patch_sha256, now=now) as act_id:
                return True, act_id
        except ActivationRejected as err:
            return False, str(err)

    def begin_rollback(
        self,
        *,
        idempotency_key: str,
        from_ref: str,
        to_ref: str,
        reason: str,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[RollbackOperation, bool]:
        """幂等创建回滚单；若 idempotency_key 已存在则直接返回原记录且 created=False。"""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM rollbacks WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    conn.execute("COMMIT")
                    return self._row_to_rollback(existing), False
                rb_id = f"rb_{secrets.token_hex(6)}"
                conn.execute(
                    """
                    INSERT INTO rollbacks
                        (rollback_id, idempotency_key, from_ref, to_ref, reason, state, verification_detail, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'requested', '', ?, ?, ?)
                    """,
                    (rb_id, idempotency_key, from_ref, to_ref, reason, json.dumps(metadata or {}, ensure_ascii=False), now, now),
                )
                row = conn.execute("SELECT * FROM rollbacks WHERE rollback_id=?", (rb_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_rollback(row), True
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def update_rollback_state(
        self,
        rollback_id: str,
        *,
        state: str,
        verification_detail: str = "",
    ) -> RollbackOperation:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE rollbacks
                    SET state=?, verification_detail=?, updated_at=?
                    WHERE rollback_id=?
                    """,
                    (state, verification_detail, now, rollback_id),
                )
                row = conn.execute("SELECT * FROM rollbacks WHERE rollback_id=?", (rollback_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_rollback(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def meta_policy_stats(self, meta_policy_id: str) -> dict[str, Any]:
        """按作者元策略统计独立任务通过率、首轮命中率、护栏拦截率与盲测过拟合率（单条 SQL 聚合）。"""
        accepted_state = str(CandidateState.ACCEPTED)
        guardrail_state = str(CandidateState.REJECTED_GUARDRAIL)
        holdout_state = str(CandidateState.REJECTED_HOLDOUT)
        try:
            with closing(self._connect(readonly=True)) as conn:
                row = conn.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = ?) AS exp_total,
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = ? AND status = 'accepted') AS exp_accepted,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = ?) AS cand_total,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = ? AND round_index = 1 AND state = ?) AS first_accepts,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = ? AND state = ?) AS guardrail_rejects,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = ? AND state = ?) AS holdout_rejects,
                        (SELECT AVG(diff_lines) FROM candidates WHERE author_meta_policy_id = ? AND state = ?) AS avg_diff
                    """,
                    (
                        meta_policy_id,
                        meta_policy_id,
                        meta_policy_id,
                        meta_policy_id,
                        accepted_state,
                        meta_policy_id,
                        guardrail_state,
                        meta_policy_id,
                        holdout_state,
                        meta_policy_id,
                        accepted_state,
                    ),
                ).fetchone()
        except sqlite3.OperationalError as err:
            if "no such table" in str(err).lower():
                self._ensure_schema(force=True)
                return self.meta_policy_stats(meta_policy_id)
            raise

        total_exps = int(row["exp_total"] or 0) if row else 0
        accepted_exps = int(row["exp_accepted"] or 0) if row else 0
        avg_diff = row["avg_diff"] if row else None
        return {
            "meta_policy_id": meta_policy_id,
            "experiments_total": total_exps,
            "experiments_accepted": accepted_exps,
            "pass_rate": round(accepted_exps / total_exps, 4) if total_exps else 0.0,
            "first_round_accepts": int(row["first_accepts"] or 0) if row else 0,
            "candidates_total": int(row["cand_total"] or 0) if row else 0,
            "guardrail_rejects": int(row["guardrail_rejects"] or 0) if row else 0,
            "holdout_rejects": int(row["holdout_rejects"] or 0) if row else 0,
            "avg_accepted_diff_lines": round(float(avg_diff), 1) if avg_diff is not None else 0.0,
        }

    def read_summary(
        self,
        *,
        experiments_limit: int = 15,
        now: float | None = None,
    ) -> dict[str, Any]:
        """单连接双查询聚合读取控制台所需的激活数、m0/m1 统计与近期实验列表。"""
        cutoff = (time.time() if now is None else float(now)) - 86400.0
        accepted_state = str(CandidateState.ACCEPTED)
        guardrail_state = str(CandidateState.REJECTED_GUARDRAIL)
        holdout_state = str(CandidateState.REJECTED_HOLDOUT)
        try:
            with closing(self._connect(readonly=True)) as conn:
                agg = conn.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM activations WHERE activated_at >= ?) AS activations_24h,
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = 'm0_naive') AS m0_exp_total,
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = 'm0_naive' AND status = 'accepted') AS m0_exp_acc,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm0_naive') AS m0_cand_total,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm0_naive' AND round_index = 1 AND state = ?) AS m0_first_acc,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm0_naive' AND state = ?) AS m0_guard_rej,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm0_naive' AND state = ?) AS m0_hold_rej,
                        (SELECT AVG(diff_lines) FROM candidates WHERE author_meta_policy_id = 'm0_naive' AND state = ?) AS m0_avg_diff,
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = 'm1_structured_surgical') AS m1_exp_total,
                        (SELECT COUNT(*) FROM experiments WHERE meta_policy_id = 'm1_structured_surgical' AND status = 'accepted') AS m1_exp_acc,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm1_structured_surgical') AS m1_cand_total,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm1_structured_surgical' AND round_index = 1 AND state = ?) AS m1_first_acc,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm1_structured_surgical' AND state = ?) AS m1_guard_rej,
                        (SELECT COUNT(*) FROM candidates WHERE author_meta_policy_id = 'm1_structured_surgical' AND state = ?) AS m1_hold_rej,
                        (SELECT AVG(diff_lines) FROM candidates WHERE author_meta_policy_id = 'm1_structured_surgical' AND state = ?) AS m1_avg_diff
                    """,
                    (
                        cutoff,
                        accepted_state,
                        guardrail_state,
                        holdout_state,
                        accepted_state,
                        accepted_state,
                        guardrail_state,
                        holdout_state,
                        accepted_state,
                    ),
                ).fetchone()
                exp_rows = conn.execute(
                    "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?",
                    (max(1, int(experiments_limit)),),
                ).fetchall()
        except sqlite3.OperationalError as err:
            if "no such table" in str(err).lower():
                self._ensure_schema(force=True)
                return self.read_summary(experiments_limit=experiments_limit, now=now)
            raise

        def _pack_stats(prefix: str, policy_id: str) -> dict[str, Any]:
            total = int(agg[f"{prefix}_exp_total"] or 0) if agg else 0
            acc = int(agg[f"{prefix}_exp_acc"] or 0) if agg else 0
            avg_val = agg[f"{prefix}_avg_diff"] if agg else None
            return {
                "meta_policy_id": policy_id,
                "experiments_total": total,
                "experiments_accepted": acc,
                "pass_rate": round(acc / total, 4) if total else 0.0,
                "first_round_accepts": int(agg[f"{prefix}_first_acc"] or 0) if agg else 0,
                "candidates_total": int(agg[f"{prefix}_cand_total"] or 0) if agg else 0,
                "guardrail_rejects": int(agg[f"{prefix}_guard_rej"] or 0) if agg else 0,
                "holdout_rejects": int(agg[f"{prefix}_hold_rej"] or 0) if agg else 0,
                "avg_accepted_diff_lines": round(float(avg_val), 1) if avg_val is not None else 0.0,
            }

        exps: list[dict[str, Any]] = []
        for r in exp_rows:
            item = dict(r)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            exps.append(item)
        return {
            "experiments_count": len(exps),
            "activations_24h": int(agg["activations_24h"] or 0) if agg else 0,
            "m0_stats": _pack_stats("m0", "m0_naive"),
            "m1_stats": _pack_stats("m1", "m1_structured_surgical"),
            "recent_experiments": exps,
        }

    def list_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect(readonly=True)) as conn:
            rows = conn.execute(
                "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            out.append(item)
        return out

    @staticmethod
    def _row_to_rollback(row: sqlite3.Row) -> RollbackOperation:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return RollbackOperation(
            rollback_id=row["rollback_id"],
            idempotency_key=row["idempotency_key"],
            from_ref=row["from_ref"],
            to_ref=row["to_ref"],
            reason=row["reason"],
            state=row["state"],
            verification_detail=row["verification_detail"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=meta if isinstance(meta, dict) else {},
        )
