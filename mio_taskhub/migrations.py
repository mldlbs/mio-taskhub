"""Schema migrations for mio-taskhub. Runs on startup, idempotent."""
import contextlib

from sqlalchemy import inspect, text


def run_migrations(target_engine=None):  # noqa: C901
    """Apply all schema migrations. Idempotent — safe to run on every startup."""
    eng = target_engine
    if eng is None:
        from mio_taskhub.db import engine
        eng = engine

    with eng.connect() as conn:
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}

        if "task" in tables:
            _migrate_task(conn)
            _migrate_task_diff_gate(conn)
            _migrate_task_hierarchy(conn)
            _migrate_task_decomposition(conn)
            _migrate_task_completion_gate(conn)
            _migrate_task_doc_statuses_gap_review(conn)
        if "run" in tables:
            _migrate_run_diff_gate(conn)
            _migrate_run_evidence(conn)
            _migrate_run_token(conn)
        if "taskreview" in tables:
            _migrate_task_review_identity(conn)
            _migrate_task_review_receipt(conn)
        if "idea" in tables:
            _migrate_idea(conn)
            _migrate_idea_assumption_link(conn)
        if "ideahistory" in tables:
            _migrate_ideahistory(conn)
        if "discussion" in tables:
            _migrate_discussion(conn)
        if "event" in tables:
            _migrate_event(conn)
        if "ideachange" in tables:
            _migrate_ideachange(conn)
        if "ideauserpref" in tables:
            _migrate_idea_user_pref(conn)
        if "readevidence" in tables:
            _migrate_read_evidence(conn)
        if "ratchetbaseline" in tables:
            _migrate_ratchet_baseline(conn)

        _migrate_observability(conn)
        _migrate_approval_gap_snapshot(conn)
        if "material_witness" in tables:
            _migrate_materials(conn)
        _drop_orphan_tables(conn)

        conn.commit()


def _migrate_materials(conn):
    """素材库：部分唯一索引兜底（一条素材只有一个主出处）。"""
    with contextlib.suppress(Exception):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_witness_primary "
            "ON material_witness (material_id) WHERE is_primary = 1"
        ))


def _migrate_approval_gap_snapshot(conn):
    """审批前查漏快照表（规格 §2.7）。CREATE IF NOT EXISTS + 索引，重复跑幂等。

    与 models.ApprovalGapSnapshot 的字段一一对应；created_at 存 ISO8601 字符串。
    """
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS approval_gap_snapshot ("
        "id VARCHAR PRIMARY KEY, "
        "task_id VARCHAR NOT NULL, "
        "kind VARCHAR NOT NULL, "
        "content_sha VARCHAR NOT NULL DEFAULT '', "
        "verdict VARCHAR NOT NULL DEFAULT 'UNCOVERED', "
        "items JSON NOT NULL DEFAULT '{}', "
        "trigger VARCHAR NOT NULL DEFAULT 'manual', "
        "actor VARCHAR NOT NULL DEFAULT '', "
        "forced BOOLEAN NOT NULL DEFAULT 0, "
        "created_at VARCHAR NOT NULL)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_approval_gap_snapshot_task_id "
        "ON approval_gap_snapshot (task_id)"))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_approval_gap_snapshot_kind "
        "ON approval_gap_snapshot (kind)"))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_approval_gap_snapshot_created_at "
        "ON approval_gap_snapshot (created_at)"))


def _migrate_task_doc_statuses_gap_review(conn):
    """为存量 task.doc_statuses 的每个 kind 注入 gap_review 默认值，不覆盖已存在的。

    沉默 = UNCOVERED：存量任务不能因「没有载体」被默认当作已确认。
    幂等：只在缺 gap_review 时写回，重复启动不再改动任何行。
    """
    import json as _json

    from mio_taskhub.approval_gap import gap_review_default

    rows = conn.execute(text(
        "SELECT id, doc_statuses FROM task "
        "WHERE doc_statuses IS NOT NULL AND doc_statuses != ''"
    )).fetchall()
    for task_id, raw in rows:
        try:
            statuses = _json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (ValueError, TypeError):
            continue
        if not isinstance(statuses, dict):
            continue
        changed = False
        for _kind, entry in statuses.items():
            if not isinstance(entry, dict) or isinstance(entry.get('gap_review'), dict):
                continue
            entry['gap_review'] = gap_review_default()
            changed = True
        if changed:
            conn.execute(
                text("UPDATE task SET doc_statuses = :ds WHERE id = :tid"),
                {"ds": _json.dumps(statuses, ensure_ascii=False), "tid": task_id},
            )


def _drop_orphan_tables(conn):
    """清理确认为孤儿的历史表（能力收敛审计，2026-10-01）。

    `plan` 表：`Plan` SQLModel 模型已删除——实际 night plan 走内存 NightPlan +
    文件落盘（~/.mio_taskhub/night_plans/*.json），此 DB 表从无写入/读取，
    经全库引用扫描确认零引用。DROP 以消除"看起来支持、实际不存在"的概念。
    幂等：IF EXISTS；仅在新版启动时执行一次（表已不存在则无操作）。
    """
    conn.execute(text("DROP TABLE IF EXISTS plan"))


def _migrate_ratchet_baseline(conn):
    """棘轮基线：一个 (task_id, kind, metric) 只保留一行。"""
    with contextlib.suppress(Exception):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ratchet_task_kind_metric "
            "ON ratchetbaseline (task_id, kind, metric)"
        ))


def _migrate_read_evidence(conn):
    """Read Evidence：一个 (run_id, document_kind) 只保留一行（upsert 幂等兜底）。"""
    with contextlib.suppress(Exception):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_read_evidence_run_kind "
            "ON readevidence (run_id, document_kind)"
        ))


def _migrate_task(conn):  # noqa: C901, PLR0912
    """Task table migrations: stage columns, depends_on, indexes, retry, M1 timestamps."""
    cols = {c["name"] for c in inspect(conn).get_columns("task")}
    if "stage" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN stage VARCHAR NOT NULL DEFAULT 'READY'"))
    if "spec_path" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN spec_path VARCHAR NOT NULL DEFAULT ''"))
    if "plan_path" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN plan_path VARCHAR NOT NULL DEFAULT ''"))
    if "review_result" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN review_result VARCHAR NOT NULL DEFAULT ''"))
    if "doc_paths" not in cols:
        # kind -> path 映射（JSON）。历史行回填 '{}'，避免 SQLAlchemy JSON 读出 NULL。
        conn.execute(text("ALTER TABLE task ADD COLUMN doc_paths JSON"))
        conn.execute(text("UPDATE task SET doc_paths = '{}' WHERE doc_paths IS NULL"))
        # 已有 spec_path/plan_path 的历史任务迁移进 doc_paths（Python 组装 JSON，
        # 避免路径含引号/反斜杠时拼接出非法 JSON）；二者此后保持同步。
        import json as _json_dp
        doc_rows = conn.execute(text(
            "SELECT id, spec_path, plan_path FROM task "
            "WHERE (spec_path IS NOT NULL AND spec_path != '') "
            "   OR (plan_path IS NOT NULL AND plan_path != '')"
        )).fetchall()
        for _id, _spec, _plan in doc_rows:
            migrated = {}
            if _spec and _spec.strip():
                migrated["spec"] = _spec.strip()
            if _plan and _plan.strip():
                migrated["plan"] = _plan.strip()
            if migrated:
                conn.execute(
                    text("UPDATE task SET doc_paths=:dp WHERE id=:tid"),
                    {"dp": _json_dp.dumps(migrated, ensure_ascii=False), "tid": _id},
                )
    if "idea_id" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN idea_id VARCHAR NOT NULL DEFAULT ''"))
    if "task_kind" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN task_kind VARCHAR NOT NULL DEFAULT 'NORMAL'"))
    if "fallback_after" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN fallback_after INTEGER"))
    if "depends_on" in cols:
        import json as _json

        from mio_taskhub.dependency import normalize_depends
        dep_rows = conn.execute(text("SELECT id, depends_on FROM task")).fetchall()
        for _id, _val in dep_rows:
            norm = normalize_depends(_val)
            if _val != _json.dumps(norm, separators=(",", ":")):
                conn.execute(text("UPDATE task SET depends_on=:dp WHERE id=:tid"),
                             {"dp": _json.dumps(norm, separators=(",", ":")), "tid": _id})
    conn.execute(text(
        "UPDATE task SET stage = 'BRAINSTORMING' WHERE stage = 'brainstorming'"
    ))
    conn.execute(text("UPDATE task SET stage = 'DESIGN' WHERE stage = 'design'"))
    conn.execute(text("UPDATE task SET stage = 'PLANNING' WHERE stage = 'planning'"))
    conn.execute(text("UPDATE task SET stage = 'READY' WHERE stage = 'ready'"))
    conn.execute(text("UPDATE task SET stage = 'IMPLEMENTING' WHERE stage = 'implementing'"))
    conn.execute(text("UPDATE task SET stage = 'REVIEW' WHERE stage = 'review'"))
    conn.execute(text("UPDATE task SET stage = 'DONE' WHERE stage = 'done'"))
    conn.execute(text("UPDATE task SET stage = 'CANCELLED' WHERE stage = 'cancelled'"))
    _idx = conn.execute(text("PRAGMA index_list('task')")).fetchall()
    if not any(r[1] == 'uq_task_active_change_tracking' for r in _idx):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_active_change_tracking "
            "ON task (idea_id) WHERE task_kind = 'CHANGE_TRACKING' "
            "AND state NOT IN ('COMPLETED', 'CANCELLED')"
        ))
    tcols_retry = {c["name"] for c in inspect(conn).get_columns("task")}
    if "retry_at" not in tcols_retry:
        conn.execute(text("ALTER TABLE task ADD COLUMN retry_at DATETIME"))
    if "retry_count" not in tcols_retry:
        conn.execute(text("ALTER TABLE task ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"))
    tcols_m1 = {c["name"] for c in inspect(conn).get_columns("task")}
    m1_additions = [
        ("claimed_at",          "DATETIME"),
        ("running_started_at",  "DATETIME"),
        ("review_started_at",   "DATETIME"),
        ("completed_at",        "DATETIME"),
        ("failed_at",           "DATETIME"),
        ("cancelled_at",        "DATETIME"),
        ("last_transition_at",  "DATETIME"),
        ("block_reason",        "VARCHAR NOT NULL DEFAULT ''"),
        ("bounce_count",        "INTEGER NOT NULL DEFAULT 0"),
    ]
    for col, typedef in m1_additions:
        if col not in tcols_m1:
            conn.execute(text(f"ALTER TABLE task ADD COLUMN {col} {typedef}"))
    if "created_at" in tcols_m1:
        conn.execute(text(
            "UPDATE task SET last_transition_at = created_at "
            "WHERE last_transition_at IS NULL"
        ))
    if "doc_statuses" not in tcols_m1:
        # kind -> {state, at, note}（文档生命周期状态机，JSON）。历史行回填 '{}'。
        conn.execute(text("ALTER TABLE task ADD COLUMN doc_statuses JSON"))
        conn.execute(text("UPDATE task SET doc_statuses = '{}' WHERE doc_statuses IS NULL"))
    if "grab_mode" not in tcols_m1:
        # FR-1：调度方式标记。True = 仅允许 Agent 主动领取（不进 dispatcher 候选）。
        # **默认值必须是 0（False）** —— 存量任务行为必须与改造前完全一致。
        # 不加索引：候选查询已有 (state, stage) 条件，加布尔列索引收益极低。
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN grab_mode BOOLEAN NOT NULL DEFAULT 0"))
        conn.execute(text("UPDATE task SET grab_mode = 0 WHERE grab_mode IS NULL"))
    if "doc_gate_exempt" not in tcols_m1:
        # 文档链门控豁免（2026-10-10 审计 P0-1）。
        # 背景：此前「doc_statuses 为空 → 不校验」被当成历史任务豁免，但**新建任务的
        # doc_statuses 本来就是空的**，等于 spec/api/plan 的生命周期门控在常态路径上从未生效
        # （实测：新任务可无任何文档 approved 一路走到 ready）。
        # 修法：把豁免从「隐式推断」改为「显式数据」。列默认 0（受门控），并把**加此列之前
        # 已存在的全部存量任务**置 1，保证历史数据行为与改造前完全一致。
        # 该 UPDATE 只在首次加列时执行一次，之后新建任务不再被置 1。
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN doc_gate_exempt BOOLEAN NOT NULL DEFAULT 0"))
        conn.execute(text("UPDATE task SET doc_gate_exempt = 1 WHERE doc_gate_exempt = 0"))


def _migrate_task_diff_gate(conn):
    """窄门禁豁免列（2026-10-21 任务 d468e633 FR-10）。

    与 `_migrate_task` 里的 `doc_gate_exempt` 同一套路：
    列默认 0（受门禁），并把**加此列之前已存在的全部存量任务**置 1，
    保证迁移前行为完全不变。该 UPDATE 只在首次加列时执行一次。

    幂等：列已存在则整段跳过，重复执行不报错。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("task")}
    if "diff_gate_exempt" in cols:
        return
    conn.execute(text(
        "ALTER TABLE task ADD COLUMN diff_gate_exempt BOOLEAN NOT NULL DEFAULT 0"))
    conn.execute(text(
        "UPDATE task SET diff_gate_exempt = 1 WHERE diff_gate_exempt = 0"))


def _migrate_task_hierarchy(conn):
    """P2a 任务层级列：parent_id / role + parent 索引。

    兼容性硬约束：存量任务必须继续按普通可领取任务处理。
    - role 默认 'leaf'，SQLite ADD COLUMN 会把历史行填成 'leaf'；
    - parent_id 默认 NULL（顶层任务）；
    - 重复执行幂等：按列存在性判断，索引用 IF NOT EXISTS。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("task")}
    if "parent_id" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN parent_id VARCHAR"))
    if "role" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN role VARCHAR NOT NULL DEFAULT 'leaf'"))
        conn.execute(text("UPDATE task SET role = 'leaf' WHERE role IS NULL"))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_task_parent_id ON task(parent_id)"))


def _migrate_task_decomposition(conn):
    """P2b 拆分列：complexity / context_package / decomposition。

    存量任务三列均为 NULL（未分类、无上下文包、未拆分），行为不变。
    重复执行幂等：按列存在性判断。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("task")}
    if "complexity" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN complexity VARCHAR"))
    if "context_package" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN context_package TEXT"))
    if "decomposition" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN decomposition TEXT"))


def _migrate_task_completion_gate(conn):
    """Phase 1 完成门禁列：tier / 偏离 / 人工确认 / completion_run_id。"""
    cols = {c["name"] for c in inspect(conn).get_columns("task")}
    if "gate_tier" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN gate_tier VARCHAR(16) NOT NULL DEFAULT 'light'"))
        conn.execute(text("UPDATE task SET gate_tier = 'light' WHERE gate_tier IS NULL"))
    if "gate_tier_reason" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN gate_tier_reason VARCHAR(64) NOT NULL DEFAULT ''"))
    if "deviations" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN deviations JSON"))
        conn.execute(text("UPDATE task SET deviations = '[]' WHERE deviations IS NULL"))
    if "human_confirmed_at" not in cols:
        conn.execute(text("ALTER TABLE task ADD COLUMN human_confirmed_at DATETIME"))
    if "human_confirmed_by" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN human_confirmed_by VARCHAR(64) NOT NULL DEFAULT ''"))
    if "human_confirm_note" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN human_confirm_note VARCHAR(500) NOT NULL DEFAULT ''"))
    if "completion_run_id" not in cols:
        conn.execute(text(
            "ALTER TABLE task ADD COLUMN completion_run_id VARCHAR(64) NOT NULL DEFAULT ''"))


def _migrate_run_evidence(conn):
    """Phase 1：Run.evidence JSON。存量 run 为 NULL（无证据）。"""
    cols = {c["name"] for c in inspect(conn).get_columns("run")}
    if "evidence" not in cols:
        conn.execute(text("ALTER TABLE run ADD COLUMN evidence JSON"))


def _migrate_task_review_identity(conn):
    """评审人身份验证（F-004 收尾，2026-11-12）：TaskReview.reviewer_verified / verified_run_id。

    评审提交可带 per-run token（`X-Run-Token` 头或 body.run_token）证明
    「评审人 = 该 run 的 agent」；人审路径不带 token，两列保持默认值
    （reviewer_verified=0），信任级别与此前一致——False 是「未验证声明」，
    不是「验证失败」。
    幂等：列已存在则跳过。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("taskreview")}
    if "reviewer_verified" not in cols:
        conn.execute(text("ALTER TABLE taskreview ADD COLUMN reviewer_verified BOOLEAN DEFAULT 0"))
    if "verified_run_id" not in cols:
        conn.execute(text("ALTER TABLE taskreview ADD COLUMN verified_run_id VARCHAR(32)"))


def _migrate_task_review_receipt(conn):
    """Commit-bound Review Receipt columns; legacy reviews remain explicitly unbound."""
    cols = {c["name"] for c in inspect(conn).get_columns("taskreview")}
    additions = {
        "receipt_version": "INTEGER",
        "receipt_status": "VARCHAR NOT NULL DEFAULT 'unbound'",
        "receipt_reason": "VARCHAR NOT NULL DEFAULT ''",
        "target_commit": "VARCHAR(40)",
        "base_commit": "VARCHAR(40)",
        "spec_fingerprint": "VARCHAR(71)",
        "scope_fingerprint": "VARCHAR(71)",
        "verification_receipt_id": "VARCHAR(64)",
        "review_scope": "JSON",
    }
    for name, ddl in additions.items():
        if name not in cols:
            conn.execute(text(f"ALTER TABLE taskreview ADD COLUMN {name} {ddl}"))


def _migrate_run_token(conn):
    """per-run 凭据（F-005 第 2 步，2026-11-11）：Run.token_hash。

    只存 sha256(token)，明文只在 claim 响应里出现一次。存量 run 留 NULL——
    无凭据可比对，`verify_run_token` 对 NULL 走宽松兼容（不 403），
    `MIO_TASKHUB_RUN_TOKEN_REQUIRED=1` 对 NULL run 也放行（无法凭空补发）。
    幂等：列已存在则跳过。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("run")}
    if "token_hash" not in cols:
        conn.execute(text("ALTER TABLE run ADD COLUMN token_hash VARCHAR(64)"))


def _migrate_run_diff_gate(conn):
    """窄门禁的 run 侧三列（d468e633 FR-11）。

    diff_summary / annotations 为 JSON，rejections 为整数计数。
    存量 run 一律留空（None / [] / 0）——「没采到」不是「采到空」。

    幂等：列已存在则整段跳过。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("run")}
    if "diff_summary" not in cols:
        conn.execute(text("ALTER TABLE run ADD COLUMN diff_summary JSON"))
    if "annotations" not in cols:
        conn.execute(text("ALTER TABLE run ADD COLUMN annotations JSON"))
        conn.execute(text("UPDATE run SET annotations = '[]' WHERE annotations IS NULL"))
    if "rejections" not in cols:
        conn.execute(text(
            "ALTER TABLE run ADD COLUMN rejections INTEGER NOT NULL DEFAULT 0"))
        conn.execute(text("UPDATE run SET rejections = 0 WHERE rejections IS NULL"))


def _migrate_idea(conn):  # noqa: C901
    """Idea table migrations: version, review fields, ADR extension fields."""
    icols = {c["name"] for c in inspect(conn).get_columns("idea")}
    if "version" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN version INTEGER NOT NULL DEFAULT 1"))
    if "last_reviewed_at" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN last_reviewed_at DATETIME"))
    if "review_count" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN review_count INTEGER NOT NULL DEFAULT 0"))
    if "idea_type" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN idea_type VARCHAR NOT NULL DEFAULT 'IDEA'"))
    if "adr_number" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN adr_number INTEGER"))
    if "adr_status" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN adr_status VARCHAR"))
    if "superseded_by" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN superseded_by VARCHAR"))
    if "madr_context" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN madr_context TEXT"))
    if "madr_decision" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN madr_decision TEXT"))
    if "madr_consequences" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN madr_consequences TEXT"))
    if "madr_alternatives" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN madr_alternatives TEXT"))
    if "adr_file_path" not in icols:
        conn.execute(text("ALTER TABLE idea ADD COLUMN adr_file_path VARCHAR"))
    # 想法落地闭环 P0 结构化字段（FR-1）：可空列，旧行保持 NULL
    for col, ddl in (
        ("goal", "TEXT"),
        ("success_metric", "TEXT"),
        ("constraints", "TEXT"),
        ("out_of_scope", "TEXT"),
        ("assumptions", "JSON"),
        ("risks", "JSON"),
        ("mvp_scope", "TEXT"),
        ("tags", "JSON"),
        # 想法落地闭环 P1 包 B（FR-11）：Mio 假设 id 引用列表，可空旧行 NULL
        ("hypotheses", "JSON"),
    ):
        if col not in icols:
            conn.execute(text(f"ALTER TABLE idea ADD COLUMN {col} {ddl}"))


def _migrate_idea_assumption_link(conn):  # noqa: C901
    """P3 FR-28：假设关联表建表 + 幂等回填。

    行来源 = Idea.hypotheses[]（关联本身）；status/note/confirmed_by 从
    Idea.assumptions JSON 按 hid 匹配回填（容忍 {hid: {...}} 与含 id/hid 对象两种形态）。
    已有 (idea_id, hypothesis_id) 行跳过 —— 可重复启动。
    """
    import json
    import uuid
    from datetime import datetime, timezone

    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS ideaassumptionlink ("
        "id VARCHAR PRIMARY KEY, "
        "idea_id VARCHAR NOT NULL, "
        "hypothesis_id VARCHAR NOT NULL, "
        "status VARCHAR NOT NULL DEFAULT 'unverified', "
        "note VARCHAR NOT NULL DEFAULT '', "
        "confirmed_by VARCHAR NOT NULL DEFAULT '', "
        "updated_at DATETIME)"
    ))
    with contextlib.suppress(Exception):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_idea_assumption_link "
            "ON ideaassumptionlink (idea_id, hypothesis_id)"
        ))

    rows = conn.execute(text(
        "SELECT id, hypotheses, assumptions FROM idea"
    )).fetchall()
    existing = {}
    for r in conn.execute(text(
        "SELECT idea_id, hypothesis_id FROM ideaassumptionlink"
    )).fetchall():
        existing.setdefault(r[0], set()).add(r[1])

    now_iso = datetime.now(timezone.utc).isoformat()
    for idea_id, hyp_raw, asm_raw in rows:
        try:
            hyps = json.loads(hyp_raw) if hyp_raw else []
        except Exception:
            hyps = []
        if not isinstance(hyps, list):
            continue
        try:
            asms = json.loads(asm_raw) if asm_raw else []
        except Exception:
            asms = []
        # 假设缓存两种形态 → {hid: entry}
        asm_by_hid: dict = {}
        if isinstance(asms, dict):
            asm_by_hid = {k: (v if isinstance(v, dict) else {}) for k, v in asms.items()}
        elif isinstance(asms, list):
            for e in asms:
                if isinstance(e, dict):
                    key = e.get("hid") or e.get("id")
                    if key:
                        asm_by_hid[str(key)] = e

        have = existing.get(idea_id, set())
        for hid in hyps:
            if not isinstance(hid, str) or not hid or hid in have:
                continue
            entry = asm_by_hid.get(hid, {})
            conn.execute(text(
                "INSERT INTO ideaassumptionlink "
                "(id, idea_id, hypothesis_id, status, note, confirmed_by, updated_at) "
                "VALUES (:id, :idea_id, :hid, :status, :note, :cb, :at)"
            ), {
                "id": str(uuid.uuid4())[:8],
                "idea_id": idea_id,
                "hid": hid,
                "status": str(entry.get("status") or "unverified"),
                "note": str(entry.get("note") or ""),
                "cb": str(entry.get("confirmed_by") or ""),
                "at": now_iso,
            })


def _migrate_ideahistory(conn):
    """IdeaHistory table migrations: actor/content columns."""
    icols = {c["name"] for c in inspect(conn).get_columns("ideahistory")}
    if "actor" not in icols:
        conn.execute(text("ALTER TABLE ideahistory ADD COLUMN actor VARCHAR NOT NULL DEFAULT ''"))
    if "content" not in icols:
        conn.execute(text("ALTER TABLE ideahistory ADD COLUMN content VARCHAR NOT NULL DEFAULT ''"))


def _migrate_discussion(conn):
    """Discussion table migrations: stage/idea_id + P2 双模式四列（FR-18）。"""
    dcols = {c["name"] for c in inspect(conn).get_columns("discussion")}
    if "stage" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN stage VARCHAR NOT NULL DEFAULT 'brainstorming'"))
    if "idea_id" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN idea_id VARCHAR NOT NULL DEFAULT ''"))
    # 想法落地闭环 P2 包 C（FR-18）：mode 默认 free 兼容旧行，三个 JSON 列可空
    if "mode" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN mode VARCHAR NOT NULL DEFAULT 'free'"))
    if "roles" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN roles JSON"))
    if "review" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN review JSON"))
    if "prompt_snapshot" not in dcols:
        conn.execute(text("ALTER TABLE discussion ADD COLUMN prompt_snapshot JSON"))


def _migrate_event(conn):
    """Event table migrations: entity/entity_id columns + backfill."""
    ecols = {c["name"] for c in inspect(conn).get_columns("event")}
    if "entity" not in ecols:
        conn.execute(text("ALTER TABLE event ADD COLUMN entity VARCHAR NOT NULL DEFAULT ''"))
    if "entity_id" not in ecols:
        conn.execute(text("ALTER TABLE event ADD COLUMN entity_id VARCHAR NOT NULL DEFAULT ''"))
    conn.execute(text(
        "UPDATE event SET entity='run', entity_id=run_id WHERE entity='' AND run_id IS NOT NULL AND run_id != ''"
    ))


def _migrate_ideachange(conn):
    """IdeaChange table migrations: change_type column."""
    iccols = {c["name"] for c in inspect(conn).get_columns("ideachange")}
    if "change_type" not in iccols:
        conn.execute(text("ALTER TABLE ideachange ADD COLUMN change_type VARCHAR NOT NULL DEFAULT 'FIELD_CHANGE'"))


def _migrate_idea_user_pref(conn):
    """IdeaUserPref：一个 (idea_id, user, rule_id) 只保留一行（dismiss upsert 幂等）。"""
    with contextlib.suppress(Exception):
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_idea_user_pref "
            "ON ideauserpref (idea_id, user, rule_id)"
        ))


def _migrate_observability(conn):
    """Create observability tables: alertrule, slosnapshot, insight."""
    tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    if "insight" not in tables:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS insight (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts FLOAT NOT NULL,
                kind VARCHAR NOT NULL,
                title VARCHAR NOT NULL,
                description TEXT NOT NULL,
                severity VARCHAR NOT NULL DEFAULT 'info',
                metric_name VARCHAR,
                metric_value FLOAT,
                baseline FLOAT,
                recommendation TEXT,
                auto_action TEXT,
                acknowledged BOOLEAN DEFAULT 0
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_insight_ts ON insight(ts)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_insight_kind ON insight(kind)"))
    if "alertrule" not in tables:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS alertrule (
                id VARCHAR PRIMARY KEY,
                name VARCHAR NOT NULL,
                metric VARCHAR NOT NULL,
                condition VARCHAR NOT NULL,
                threshold FLOAT NOT NULL,
                severity VARCHAR NOT NULL DEFAULT 'warning',
                enabled BOOLEAN NOT NULL DEFAULT 1,
                cooldown_seconds INTEGER NOT NULL DEFAULT 300,
                last_fired_at FLOAT,
                notify_channels TEXT,
                notify_config TEXT,
                created_at FLOAT NOT NULL,
                updated_at FLOAT NOT NULL
            )
        """))
    if "slosnapshot" not in tables:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS slosnapshot (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts FLOAT NOT NULL,
                availability FLOAT,
                error_budget_remaining FLOAT,
                latency_avg_ms FLOAT,
                success_rate FLOAT,
                failure_rate FLOAT,
                throughput_24h INTEGER,
                task_total INTEGER,
                cpu_percent FLOAT,
                memory_percent FLOAT,
                db_pool_utilization FLOAT,
                extra TEXT
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_slosnapshot_ts ON slosnapshot(ts)"))
    # 兼容已有库：补 model 后续新增的列（否则 INSERT 报 no column 被静默吞掉 → 快照恒为 0 行）
    if "slosnapshot" in tables:
        _cols = {r[1] for r in conn.execute(text("PRAGMA table_info(slosnapshot)")).fetchall()}
        if "task_total" not in _cols:
            conn.execute(text("ALTER TABLE slosnapshot ADD COLUMN task_total INTEGER"))
    if "alertaudit" not in tables:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS alertaudit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts FLOAT NOT NULL,
                alert_name VARCHAR NOT NULL,
                severity VARCHAR NOT NULL,
                action VARCHAR NOT NULL,
                message TEXT,
                metric_value FLOAT,
                threshold FLOAT,
                duration_seconds FLOAT
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_alertaudit_ts ON alertaudit(ts)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_alertaudit_name ON alertaudit(alert_name)"))
    if "depmetricssnapshot" not in tables:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS depmetricssnapshot (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts FLOAT NOT NULL,
                dep VARCHAR NOT NULL,
                op VARCHAR NOT NULL,
                count INTEGER,
                errors INTEGER,
                avg_ms FLOAT,
                p50_ms FLOAT,
                p90_ms FLOAT,
                p99_ms FLOAT,
                max_ms FLOAT,
                error_rate FLOAT
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_depmetricssnapshot_ts ON depmetricssnapshot(ts)"))
