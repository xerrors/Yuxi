"""在正式 v0.8.0 的业务库上补齐新版本结构。"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from yuxi.modules.agents.models.session_commands import SessionCommand
from yuxi.modules.sandbox.models import SandboxExecution
from yuxi.modules.workspace.models import WorkspaceRecentFiles, WorkspaceUsage


async def upgrade_business_schema(conn: AsyncConnection) -> None:
    """在插件迁移的同一事务内更新会话、工作区、命令和计划表。"""
    await conn.execute(text("ALTER TABLE sessions ADD COLUMN agent_state_view JSONB"))
    await remove_session_paths(conn)
    await conn.run_sync(WorkspaceRecentFiles.__table__.create)
    await conn.run_sync(WorkspaceUsage.__table__.create)
    # v2 没有历史对话命令，插件迁移已在锁内确认旧同步操作排空。
    await conn.execute(text("DROP TABLE sandbox_commands"))
    await conn.execute(text("ALTER TABLE user_sandboxes ADD COLUMN pause_check_required BOOLEAN NOT NULL DEFAULT FALSE"))
    await conn.run_sync(SandboxExecution.__table__.create)
    await conn.run_sync(SessionCommand.__table__.create)
    await _upgrade_schedules(conn)


async def remove_session_paths(conn: AsyncConnection) -> None:
    """保留已有标题和父子关系，仅为缺少标题的协作会话沿用原名称。"""
    await conn.execute(
        text("""
        UPDATE sessions SET title=cooperation_name
        WHERE (parent_thread_id IS NOT NULL OR created_by_run_id IS NOT NULL)
          AND NULLIF(btrim(title), '') IS NULL
    """)
    )
    await conn.execute(
        text("""
        ALTER TABLE sessions
            DROP CONSTRAINT uq_sessions_tree_path,
            DROP CONSTRAINT ck_sessions_tree_shape,
            DROP COLUMN cooperation_name,
            DROP COLUMN cooperation_path,
            ADD CONSTRAINT ck_sessions_tree_shape CHECK (
                (parent_thread_id IS NULL AND tree_root_thread_id = thread_id)
                OR (parent_thread_id IS NOT NULL AND parent_thread_id <> thread_id AND tree_root_thread_id <> thread_id)
            )
    """)
    )


async def _upgrade_schedules(conn: AsyncConnection) -> None:
    """保留旧周期计划和派发记录，补齐计划与脚本触发所需的字段。"""
    await conn.execute(
        text("""
        ALTER TABLE scheduled_agent_jobs
            ADD COLUMN target VARCHAR(16) NOT NULL DEFAULT 'new',
            ADD COLUMN reuse_thread_id VARCHAR(64),
            ADD COLUMN run_at TIMESTAMPTZ,
            ADD COLUMN check_script_path VARCHAR(1024),
            ADD COLUMN check_script_digest VARCHAR(64),
            ADD COLUMN last_checked_at TIMESTAMPTZ,
            ADD COLUMN check_error TEXT,
            ADD COLUMN ends_at TIMESTAMPTZ,
            ADD COLUMN max_trigger_count INTEGER,
            ADD COLUMN trigger_count INTEGER NOT NULL DEFAULT 0,
            ALTER COLUMN cron_expression DROP NOT NULL,
            ALTER COLUMN next_run_at DROP NOT NULL,
            ALTER COLUMN project_id DROP NOT NULL,
            ADD CONSTRAINT ck_scheduled_agent_jobs_target CHECK (
                (target = 'new' AND reuse_thread_id IS NULL) OR
                (target IN ('new_once', 'this_session') AND reuse_thread_id IS NOT NULL)
            ),
            ADD CONSTRAINT ck_scheduled_agent_jobs_timing CHECK (
                (cron_expression IS NOT NULL AND run_at IS NULL AND next_run_at IS NOT NULL) OR
                (cron_expression IS NULL AND run_at IS NOT NULL AND (next_run_at IS NULL OR next_run_at = run_at))
            ),
            ADD CONSTRAINT ck_scheduled_agent_jobs_bound_project CHECK (target <> 'this_session' OR project_id IS NOT NULL),
            ADD CONSTRAINT ck_scheduled_agent_jobs_trigger_count
                CHECK (trigger_count >= 0 AND (max_trigger_count IS NULL OR max_trigger_count > 0))
        """)
    )
    await conn.execute(
        text("""
        ALTER TABLE scheduled_agent_runs
            ADD COLUMN target VARCHAR(16) NOT NULL DEFAULT 'new',
            ADD COLUMN retry_after TIMESTAMPTZ,
            ADD COLUMN dispatch_failures INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN script_event_content TEXT,
            DROP CONSTRAINT uq_scheduled_agent_runs_thread,
            ALTER COLUMN input_id DROP NOT NULL,
            ALTER COLUMN project_id DROP NOT NULL,
            ADD CONSTRAINT ck_scheduled_agent_runs_target CHECK (target IN ('new', 'new_once', 'this_session')),
            ADD CONSTRAINT ck_scheduled_agent_runs_bound_project CHECK (target <> 'this_session' OR project_id IS NOT NULL)
        """)
    )
    await conn.execute(text("CREATE INDEX ix_scheduled_agent_runs_job_thread ON scheduled_agent_runs(job_id, thread_id)"))

    # 接收回执是已提交的事实。先恢复它，再清除未提交记录的占位 Input ID。
    await conn.execute(
        text("""
        UPDATE scheduled_agent_runs r SET status='submitted', input_id=i.id, error_message=NULL
        FROM scheduled_agent_jobs j, agent_input_receipts rec JOIN agent_inputs i ON i.id=rec.input_id
        WHERE j.id=r.job_id AND rec.uid=j.uid AND i.uid=j.uid AND rec.app_id IS NULL AND i.app_id IS NULL
            AND rec.thread_id=r.thread_id AND i.thread_id=r.thread_id AND rec.idempotency_key=r.id
            AND i.source='scheduled_agent' AND i.external_id=r.id AND r.status IN ('dispatching','failed','cancelled')
        """)
    )
    await conn.execute(
        text("""
        UPDATE scheduled_agent_runs
        SET input_id=NULL,
            status=CASE status WHEN 'failed' THEN 'dispatch_failed' WHEN 'cancelled' THEN 'dispatch_cancelled' ELSE status END
        WHERE status <> 'submitted'
        """)
    )
