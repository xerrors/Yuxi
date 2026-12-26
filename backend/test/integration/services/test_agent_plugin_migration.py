"""部署插件升级在隔离 PostgreSQL Schema 上验证持久结果。"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from test.integration.support.postgres_schema import create_isolated_manager, create_legacy_sandbox_commands, drop_isolated_schema
from yuxi.infrastructure.postgres.schema import BUSINESS_SCHEMA_VERSION, require_current_schema
from yuxi.migrations.agent_plugins import apply_plugin_migration, export_plugin_migration
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables, create_schema_version_table, record_schema_version

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def create_legacy_schema(manager):
    """用当前表构造迁移路径涉及的 v0.8.0 结构和版本。"""
    await create_business_tables(manager)
    await create_knowledge_tables(manager)
    await create_schema_version_table(manager)
    async with manager.async_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE user_sandboxes DROP COLUMN pause_check_required"))
        await conn.execute(
            text(
                "DROP TABLE channel_deliveries, channel_replies, channel_wakeups, channel_routes, channel_pairings, channel_bindings, "
                "assistants, agent_inbox, session_wakeups"
            )
        )
        await conn.execute(
            text("""
                ALTER TABLE scheduled_agent_jobs
                    DROP CONSTRAINT ck_scheduled_agent_jobs_bound_project,
                    DROP CONSTRAINT ck_scheduled_agent_jobs_trigger_count,
                    ALTER COLUMN project_id SET NOT NULL,
                    DROP COLUMN check_script_path, DROP COLUMN check_script_digest,
                    DROP COLUMN last_checked_at, DROP COLUMN check_error, DROP COLUMN ends_at,
                    DROP COLUMN max_trigger_count, DROP COLUMN trigger_count
            """)
        )
        await conn.execute(
            text("""
                ALTER TABLE scheduled_agent_runs
                    DROP CONSTRAINT ck_scheduled_agent_runs_bound_project,
                    ALTER COLUMN project_id SET NOT NULL,
                    DROP COLUMN script_event_content
            """)
        )
        await conn.execute(text("ALTER TABLE scheduled_agent_jobs DROP CONSTRAINT ck_scheduled_agent_jobs_timing"))
        await conn.execute(text("ALTER TABLE scheduled_agent_jobs DROP CONSTRAINT ck_scheduled_agent_jobs_target"))
        await conn.execute(text("ALTER TABLE scheduled_agent_jobs DROP COLUMN target, DROP COLUMN run_at"))
        await conn.execute(
            text("ALTER TABLE scheduled_agent_jobs ALTER COLUMN cron_expression SET NOT NULL, ALTER COLUMN next_run_at SET NOT NULL")
        )
        await conn.execute(text("ALTER TABLE scheduled_agent_runs DROP CONSTRAINT ck_scheduled_agent_runs_target"))
        await conn.execute(
            text("ALTER TABLE scheduled_agent_runs DROP COLUMN target, DROP COLUMN retry_after, DROP COLUMN dispatch_failures")
        )
        await conn.execute(text("ALTER TABLE scheduled_agent_jobs DROP COLUMN reuse_thread_id"))
        await conn.execute(text("DROP INDEX ix_scheduled_agent_runs_job_thread"))
        await conn.execute(text("ALTER TABLE scheduled_agent_runs ADD CONSTRAINT uq_scheduled_agent_runs_thread UNIQUE(thread_id)"))
        await conn.execute(text("ALTER TABLE scheduled_agent_runs ALTER COLUMN input_id SET NOT NULL"))
        await conn.execute(text("DROP TABLE session_commands"))
        await create_legacy_sandbox_commands(conn)
        await conn.execute(text("DROP TABLE workspace_usage"))
        await conn.execute(text("DROP TABLE workspace_recent_files"))
        await conn.execute(
            text("""
            ALTER TABLE sessions DROP COLUMN agent_state_view,
                ADD COLUMN cooperation_name VARCHAR(64) NOT NULL DEFAULT 'root',
                ADD COLUMN cooperation_path VARCHAR(1024) NOT NULL DEFAULT '/root',
                ADD CONSTRAINT uq_sessions_tree_path UNIQUE(tree_root_thread_id, cooperation_path),
                DROP CONSTRAINT ck_sessions_tree_shape,
                ADD CONSTRAINT ck_sessions_tree_shape CHECK (
                    (parent_thread_id IS NULL AND tree_root_thread_id=thread_id AND cooperation_path='/root')
                    OR (parent_thread_id IS NOT NULL AND parent_thread_id<>thread_id)
                )
        """)
        )
        await conn.execute(text("ALTER TABLE mcp_servers DROP COLUMN code_owned"))
        for field in ("tool_dependencies", "mcp_dependencies", "skill_dependencies"):
            await conn.execute(text(f"ALTER TABLE skills ADD COLUMN {field} JSON NOT NULL DEFAULT '[]'"))
    await record_schema_version(manager, "business", 2)
    await record_schema_version(manager, "knowledge", 2)


async def assert_legacy_schema(conn):
    """拒绝迁移后回读源版本及旧连接表结构。"""
    assert dict((await conn.execute(text("SELECT domain,version FROM yuxi_schema_migrations"))).all()) == {"business": 2, "knowledge": 2}
    assert not await conn.scalar(
        text("""SELECT EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name='mcp_servers' AND column_name='code_owned')""")
    )


@pytest.mark.parametrize(
    "versions,apply_error,apply_message",
    [
        pytest.param({"business": 4, "knowledge": 2}, ValueError, r"插件迁移仅支持 v0\.8\.0", id="future-business"),
        pytest.param({"business": 1, "knowledge": 2}, ValueError, r"插件迁移仅支持 v0\.8\.0", id="older-business"),
        pytest.param({"business": 3, "knowledge": 2}, RuntimeError, "workspace_recent_files is missing", id="incomplete-target"),
    ],
)
async def test_plugin_migration_rejects_unsupported_schema_versions(tmp_path, versions, apply_error, apply_message):
    """混合或未发布版本在读取计划和写入前失败，源配置与表结构保持原样。"""
    schema, admin, engine, manager = await create_isolated_manager("pytest_plugin_version_guard")
    try:
        await create_legacy_schema(manager)
        async with engine.begin() as conn:
            await conn.execute(
                text("""INSERT INTO mcp_servers(slug,name,transport,enabled,auth_mode,created_by,updated_by)
                VALUES ('knowledge','Knowledge','streamable_http',1,'delegation','system','system')""")
            )
            await conn.execute(
                text("""INSERT INTO agents(slug,backend_id,name,pics,config_json,share_config,visibility,is_builtin,is_default)
                VALUES ('demo','chatbot','Demo','[]','{"context":{"mcps":["knowledge"]}}','{}','shared',false,false)""")
            )
            await conn.execute(text("DELETE FROM yuxi_schema_migrations"))
            for domain, version in versions.items():
                await conn.execute(
                    text("INSERT INTO yuxi_schema_migrations(domain,version) VALUES (:domain,:version)"),
                    {"domain": domain, "version": version},
                )
        review = tmp_path / "review"
        with pytest.raises(ValueError, match=r"插件迁移仅支持 v0\.8\.0"):
            await export_plugin_migration(manager, review)
        assert not review.exists()
        with pytest.raises(apply_error, match=apply_message):
            await apply_plugin_migration(manager, review)
        async with engine.connect() as conn:
            assert dict((await conn.execute(text("SELECT domain,version FROM yuxi_schema_migrations"))).all()) == versions
            assert await conn.scalar(text("SELECT config_json FROM agents")) == {"context": {"mcps": ["knowledge"]}}
            rows = await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
                    "AND table_name IN ('skills','mcp_servers')"
                )
            )
            columns = set(rows.scalars())
            assert {"tool_dependencies", "mcp_dependencies", "skill_dependencies"} <= columns
            assert "code_owned" not in columns
    finally:
        await drop_isolated_schema(schema, admin, engine)


@pytest.fixture
def report_plugins(monkeypatch):
    """安装接管旧连接的报表插件和仅发布新连接的插件。"""
    from yuxi.modules.extensions.mcp import builtin
    from yuxi.modules.extensions.mcp.config import BuiltinMCP
    from yuxi.modules.extensions.plugins import registry
    from yuxi.modules.extensions.plugins.base import YuxiPlugin

    class Reports(YuxiPlugin):
        """发布既有报表连接的业务插件。"""

        plugin_id = entry_skill = "report-plugin"
        name = description = "报表"
        skills = ("report-plugin",)
        mcps = (BuiltinMCP(slug="reports", manifest={"type": "http", "url": "https://reports.example/mcp"}),)

    class NewPlugin(YuxiPlugin):
        """接管已被旧管理员删除的连接标识。"""

        plugin_id = entry_skill = "new-report"
        name = description = "新报表"
        skills = ("new-report",)
        mcps = (BuiltinMCP(slug="removed", manifest={"type": "http", "url": "https://removed.example/mcp"}),)

    class DeployedReports(Reports):
        """部署插件可以继承业务基类的运行钩子。"""

    monkeypatch.setattr(registry, "REGISTERED_PLUGINS", (*registry.REGISTERED_PLUGINS, DeployedReports, NewPlugin))
    monkeypatch.setattr(builtin, "BUILTIN_MCP_SERVERS", builtin.builtin_mcp_servers())
    try:
        yield Reports
    finally:
        registry.get_plugins.cache_clear()


async def test_plugin_migration_cli_registers_models_in_a_cold_process(tmp_path):
    """验证冷进程的插件迁移及正式 v0.8.0 到当前版本的完整升级。"""
    schema, admin, engine, manager = await create_isolated_manager("pytest_plugin_cli")
    script = textwrap.dedent('''
        import os
        import runpy
        import sys
        from sqlalchemy.ext.asyncio import create_async_engine
        from yuxi.infrastructure.postgres.manager import PostgresManager
        from yuxi.infrastructure.postgres import models

        def initialize_isolated(self):
            """仅替换连接边界，将正式 CLI 的全部查询限制在测试 Schema。"""
            self.async_engine = create_async_engine(
                os.environ["POSTGRES_URL"],
                connect_args={"server_settings": {"search_path": os.environ["PLUGIN_CLI_TEST_SCHEMA"]}},
            )
            self._initialized = True

        PostgresManager.initialize = initialize_isolated
        runpy.run_module(sys.argv.pop(1), run_name="__main__")
        assert set(models.MODEL_MODULES) <= sys.modules.keys()
    ''')
    review = tmp_path / "review"
    isolated_env = {
        **os.environ,
        "PLUGIN_CLI_TEST_SCHEMA": schema,
        "YUXI_SKILL_DATA_DIR": str(tmp_path / "skills"),
    }
    try:
        await create_legacy_schema(manager)
        with pytest.raises(RuntimeError, match=rf"business=2 \(required {BUSINESS_SCHEMA_VERSION}\)"):
            await require_current_schema(manager)
        snapshot = {"model": "test:chat", "tool_approval_mode": "default"}
        async with engine.begin() as conn:
            await create_legacy_project(conn, "owner")
            await conn.execute(
                text("""
                    INSERT INTO agents(slug,backend_id,name,pics,config_json,share_config,visibility,is_builtin,is_default,created_by)
                    VALUES ('agent','ChatbotAgent','旧智能体','[]',CAST(:config AS JSON),'{}','private',false,false,'owner')
                """),
                {"config": json.dumps({"context": snapshot})},
            )
            await conn.execute(
                text("""
                    INSERT INTO sessions(thread_id,tree_root_thread_id,uid,agent_id,project_id,is_pinned,config_snapshot)
                    VALUES ('thread','thread','owner','agent','project',false,CAST(:snapshot AS JSON))
                """),
                {"snapshot": json.dumps(snapshot)},
            )
            await conn.execute(
                text("""
                INSERT INTO sessions(thread_id,tree_root_thread_id,parent_thread_id,uid,agent_id,project_id,is_pinned,
                                     title,cooperation_name,cooperation_path)
                VALUES ('child','thread','thread','owner','agent','project',false,'用户改名','old','/root/old'),
                       ('leaf','thread','child','owner','agent','project',false,NULL,'review','/root/old/review')
            """)
            )
            await create_legacy_schedule(conn)
            await conn.execute(
                text("""
                    INSERT INTO user_sandboxes(uid,generation,sandbox_id,traffic_token,envd_token,state,operation_id,last_active_at)
                    VALUES ('owner',7,'original','','fixture','paused','op',now())
                """)
            )

        for action in ("export", "apply"):
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", script, "yuxi.migrations.agent_plugins", action, str(review)],
                env=isolated_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert json.loads((review / "plan.json").read_text()) == {
                "source_version": 2,
                "confirmed_legacy_builtins": [],
                "legacy_builtin_mcps": {},
                "skills": [],
                "configs": [],
            }
            async with engine.connect() as conn:
                assert dict((await conn.execute(text("SELECT domain,version FROM yuxi_schema_migrations"))).all()) == {
                    "business": 3 if action == "apply" else 2,
                    "knowledge": 2,
                }
        async with engine.connect() as conn:
            version_row = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
        await apply_plugin_migration(manager, review)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == version_row

        from yuxi.migrations.business_v4 import upgrade
        from yuxi.migrations.business_v5 import upgrade as upgrade_channels
        from yuxi.migrations.business_v6 import upgrade as upgrade_coordination
        from yuxi.migrations.business_v7 import upgrade as upgrade_mail
        from yuxi.migrations.business_v8 import upgrade as upgrade_threads

        await upgrade(manager)
        await upgrade_channels(manager)
        await upgrade_coordination(manager)
        await upgrade_mail(manager)
        await upgrade_threads(manager)
        await require_current_schema(manager)
        async with engine.begin() as conn:
            sandbox = await conn.execute(
                text("SELECT generation,sandbox_id,state,pause_check_required FROM user_sandboxes WHERE uid='owner'")
            )
            assert sandbox.one() == (7, "original", "paused", False)
            assert await conn.scalar(text("SELECT to_regclass('sandbox_commands')")) is None
            assert await conn.scalar(text("SELECT count(*) FROM sandbox_executions")) == 0
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() "
                        "AND table_name='skills' AND column_name IN ('tool_dependencies','mcp_dependencies','skill_dependencies')"
                    )
                )
                == 0
            )
            column = await conn.execute(
                text("""SELECT data_type, is_nullable, column_default,
                       col_description('mcp_servers'::regclass, ordinal_position::int)
                       FROM information_schema.columns
                       WHERE table_schema=current_schema() AND table_name='mcp_servers' AND column_name='code_owned'""")
            )
            assert column.one() == ("boolean", "NO", "false", "由代码发布的内置连接")
            projection_type = text(
                "SELECT data_type FROM information_schema.columns WHERE table_schema=current_schema() "
                "AND table_name='sessions' AND column_name='agent_state_view'"
            )
            assert await conn.scalar(projection_type) == "jsonb"
            assert not await conn.scalar(
                text("""
                SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema()
                    AND table_name='sessions' AND column_name IN ('cooperation_name','cooperation_path')
            """)
            )
            members = await conn.execute(
                text("""
                SELECT thread_id, parent_thread_id, tree_root_thread_id, title FROM sessions
                WHERE parent_thread_id IS NOT NULL ORDER BY thread_id
            """)
            )
            assert members.all() == [("child", "thread", "thread", "用户改名"), ("leaf", "child", "thread", "review")]
            assert await conn.scalar(text("SELECT count(*) FROM session_commands")) == 0
            assert await conn.scalar(
                text("SELECT attnotnull FROM pg_attribute WHERE attrelid = 'session_commands'::regclass AND attname = 'workdir_path'")
            )
            assert await conn.scalar(text("SELECT config_json FROM agents WHERE slug='agent'")) == {"context": snapshot}
            assert await conn.scalar(text("SELECT config_snapshot FROM sessions WHERE thread_id='thread'")) == snapshot
            await assert_migrated_schedule(conn)
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def test_plugin_upgrade_rejects_old_cube_process_before_any_mutation(tmp_path):
    """导出后出现旧版沙盒进程，apply 仍拒绝迁移并保留该进程的归属。"""
    schema, admin, engine, manager = await create_isolated_manager("pytest_plugin_legacy_command")
    try:
        await create_legacy_schema(manager)
        review = tmp_path / "review"
        await export_plugin_migration(manager, review)
        async with engine.begin() as conn:
            await conn.execute(
                text("""
                    INSERT INTO user_sandboxes (uid,generation,traffic_token,envd_token,state,operation_id,last_active_at)
                    VALUES ('cube-user',1,'','','active','op',now())
                """)
            )
            await conn.execute(
                text("""
                    INSERT INTO sandbox_commands (id,uid,generation,kind,pgid,phase,deadline)
                    VALUES ('legacy-exec','cube-user',1,'file',NULL,'starting',now() + interval '1 minute')
                """)
            )
        with pytest.raises(ValueError, match="排空旧版沙盒命令"):
            await apply_plugin_migration(manager, review)
        async with engine.connect() as conn:
            await assert_legacy_schema(conn)
            assert await conn.scalar(text("SELECT to_regclass('session_commands')")) is None
            record = await conn.execute(text("SELECT kind,phase,pgid FROM sandbox_commands WHERE id='legacy-exec'"))
            assert record.one() == ("file", "starting", None)
    finally:
        await drop_isolated_schema(schema, admin, engine)


@pytest.mark.parametrize(
    "table,status,cleanup_pending",
    [
        ("agent_runs", "running", False),
        ("agent_inputs", "pending", False),
        ("agent_turns", "waiting", False),
        ("agent_runs", "cancelled", True),
    ],
)
async def test_plugin_upgrade_rejects_resumable_work_before_any_mutation(tmp_path, table, status, cleanup_pending):
    """存在可恢复执行或未完成清理时，升级保留源状态。"""
    schema, admin, engine, manager = await create_isolated_manager("pytest_plugin_pending")
    try:
        await create_legacy_schema(manager)
        async with engine.begin() as conn:
            await create_legacy_project(conn, "owner")
            await conn.execute(
                text("""INSERT INTO sessions(thread_id,tree_root_thread_id,uid,agent_id,project_id,is_pinned,config_snapshot)
                VALUES ('thread','thread','owner','agent','project',false,'{}')""")
            )
            await conn.execute(
                text("""INSERT INTO agent_turns(id,thread_id,uid,status,created_at)
                VALUES ('turn','thread','owner',:status,CURRENT_TIMESTAMP)"""),
                {"status": status if table == "agent_turns" else "completed"},
            )
            await conn.execute(
                text("""INSERT INTO agent_runs(id,execution_seq,thread_id,runtime_scope_id,agent_slug,uid,status,turn_id,source,channel,
                run_type,origin_metadata,input_payload,manifest,token_usage,runtime_cleanup_pending)
                VALUES ('run',1,'thread','thread','agent','owner',:status,'turn','chat','web',
                        'chat','{}','{}','{}','{}',:cleanup_pending)"""),
                {"status": status if table == "agent_runs" else "interrupted", "cleanup_pending": cleanup_pending},
            )
            await conn.execute(
                text("""INSERT INTO agent_inputs(id,thread_id,uid,agent_slug,kind,status,messages,attachment_file_ids,
                input_payload,source,channel,origin_metadata,created_at,cancelled_at)
                VALUES ('input','thread','owner','agent','follow_up',:status,'[]','[]','{}','chat','web','{}',CURRENT_TIMESTAMP,
                CASE WHEN CAST(:status AS VARCHAR)='cancelled' THEN CURRENT_TIMESTAMP ELSE NULL END)"""),
                {"status": status if table == "agent_inputs" else "cancelled"},
            )
        with pytest.raises(ValueError, match="完成运行时清理" if cleanup_pending else "排空"):
            await export_plugin_migration(manager, tmp_path / "review")
        async with engine.connect() as conn:
            assert await conn.scalar(text(f"SELECT status FROM {table}")) == status
        assert not (tmp_path / "review").exists()
        async with engine.begin() as conn:
            terminal = "cancelled" if table == "agent_inputs" else "completed"
            assignments = {
                "agent_inputs": ",cancelled_at=CURRENT_TIMESTAMP",
                "agent_runs": ",runtime_cleanup_pending=FALSE",
                "agent_turns": "",
            }
            await conn.execute(text(f"UPDATE {table} SET status=:status{assignments[table]}"), {"status": terminal})
        plan = await export_plugin_migration(manager, tmp_path / "review")
        assert plan["configs"] == [] and plan["skills"] == []
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def create_legacy_project(conn, uid):
    """建立旧会话引用的用户与项目。"""
    await conn.execute(
        text("""INSERT INTO users(username,uid,password_hash,role,login_failed_count,is_deleted)
        VALUES (:uid,:uid,'unused','user',0,0)"""),
        {"uid": uid},
    )
    await conn.execute(
        text("""INSERT INTO projects(id,uid,selection_status,workdir_path,directory_mode)
        VALUES ('project',:uid,'implicit','work','managed')"""),
        {"uid": uid},
    )


async def create_legacy_schedule(conn):
    """登记成功接收但未结算的任务，以及没有接收回执的失败任务。"""
    await conn.execute(
        text("""
            INSERT INTO scheduled_agent_jobs (
                id,uid,creation_request_id,creation_intent_hash,project_id,agent_slug,name,prompt,tool_approval_mode,
                cron_expression,timezone,enabled,next_run_at,created_at,updated_at
            ) VALUES (
                'job','owner','request','hash','project','agent','旧计划','开始','default',
                '0 7 * * *','UTC',true,'2030-06-01T07:00:00Z',now(),now()
            )
        """)
    )
    await conn.execute(
        text("""
            INSERT INTO scheduled_agent_runs (
                id,job_id,input_id,thread_id,trigger,occurrence_key,scheduled_for,project_id,agent_slug,session_title,prompt,
                tool_approval_mode,status,error_message,created_at
            ) VALUES
                ('receipt-run','job','placeholder-a','thread','scheduled','first',now(),'project','agent','旧计划','开始',
                 'default','failed','原派发失败',now()),
                ('failed-run','job','placeholder-b','missing-thread','scheduled','second',now(),'project','agent','旧计划','开始',
                 'default','failed','原派发失败',now())
        """)
    )
    await conn.execute(
        text("""
            INSERT INTO agent_inputs (
                id,thread_id,uid,agent_slug,kind,status,messages,attachment_file_ids,input_payload,source,channel,
                external_id,origin_metadata,created_at,cancelled_at
            ) VALUES (
                'accepted-input','thread','owner','agent','follow_up','cancelled','[]','[]','{}','scheduled_agent','worker',
                'receipt-run','{}',now(),now()
            )
        """)
    )
    await conn.execute(
        text("""
            INSERT INTO agent_input_receipts (id,idempotency_key,uid,thread_id,event_type,intent_hash,input_id,created_at)
            VALUES ('receipt','receipt-run','owner','thread','yuxi.session.create','hash','accepted-input',now())
        """)
    )


async def assert_migrated_schedule(conn):
    """回读升级后的旧计划状态、历史归属和新项目约束。"""
    job = await conn.execute(
        text("""
            SELECT target, project_id, enabled, cron_expression, next_run_at, check_script_path, max_trigger_count, trigger_count
            FROM scheduled_agent_jobs WHERE id='job'
        """)
    )
    assert job.one() == ("new", "project", True, "0 7 * * *", datetime(2030, 6, 1, 7, tzinfo=UTC), None, None, 0)
    runs = await conn.execute(
        text("SELECT id, target, project_id, status, input_id, error_message, script_event_content FROM scheduled_agent_runs ORDER BY id")
    )
    assert runs.all() == [
        ("failed-run", "new", "project", "dispatch_failed", None, "原派发失败", None),
        ("receipt-run", "new", "project", "submitted", "accepted-input", None, None),
    ]
    with pytest.raises(IntegrityError, match="ck_scheduled_agent_jobs_bound_project"):
        async with conn.begin_nested():
            await conn.execute(text("UPDATE scheduled_agent_jobs SET target='this_session', reuse_thread_id='thread', project_id=NULL"))
    await conn.execute(text("UPDATE scheduled_agent_jobs SET project_id=NULL"))
    assert await conn.scalar(text("SELECT project_id IS NULL FROM scheduled_agent_jobs WHERE id='job'")) is True
