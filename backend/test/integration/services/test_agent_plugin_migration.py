"""部署插件升级在隔离 PostgreSQL Schema 上验证持久结果。"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap

import pytest
from sqlalchemy import text

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_current_schema
from yuxi.migrations.agent_plugins import apply_plugin_migration, export_plugin_migration
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables, create_schema_version_table, record_schema_version

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def create_legacy_schema(manager):
    """用当前表构造迁移路径涉及的 v0.8.0 结构和版本。"""
    await create_business_tables(manager)
    await create_knowledge_tables(manager)
    await create_schema_version_table(manager)
    async with manager.async_engine.begin() as conn:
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
        await conn.execute(text("DROP TABLE workspace_usage"))
        await conn.execute(text("DROP TABLE workspace_recent_files"))
        await conn.execute(text("ALTER TABLE sessions DROP COLUMN agent_state_view"))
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
    "versions",
    [pytest.param({"business": 1, "knowledge": 2}, id="older-business")],
)
async def test_plugin_migration_rejects_unsupported_schema_versions(tmp_path, versions):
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
        error = r"插件迁移仅支持 v0\.8\.0"
        with pytest.raises(ValueError, match=error):
            await export_plugin_migration(manager, review)
        assert not review.exists()
        with pytest.raises(ValueError, match=error):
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
        if os.environ.get("PLUGIN_CLI_OMIT_MODELS") == "1":
            models.load_models = lambda: None
        runpy.run_module(sys.argv.pop(1), run_name="__main__")
    ''')
    review = tmp_path / "review"
    isolated_env = {
        **os.environ,
        "PLUGIN_CLI_TEST_SCHEMA": schema,
        "YUXI_SKILL_DATA_DIR": str(tmp_path / "skills"),
    }
    try:
        await create_legacy_schema(manager)

        for action, omit_models in (("export", "1"), ("export", "0"), ("apply", "0")):
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", script, "yuxi.migrations.agent_plugins", action, str(review)],
                env={**isolated_env, "PLUGIN_CLI_OMIT_MODELS": omit_models},
                capture_output=True,
                text=True,
                timeout=30,
            )
            if omit_models == "1":
                assert result.returncode != 0
                assert "InvalidRequestError" in result.stderr and "AgentEnv" in result.stderr, result.stderr
                assert not review.exists()
            else:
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
                    "business": 5 if action == "apply" else 2,
                    "knowledge": 2,
                }
        async with engine.connect() as conn:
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
            assert await conn.scalar(projection_type) is None

        with pytest.raises(RuntimeError, match="business=5"):
            await require_current_schema(manager)
        for module, version in (
            ("agent_state_view", 6),
            ("workspace_recent_files", 7),
            ("workspace_usage", 8),
            ("scheduled_task_targets", 9),
            ("session_commands", 10),
            ("planned_tasks", 12),
            ("session_cooperation_plugin", 13),
        ):
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", script, f"yuxi.migrations.{module}"],
                env=isolated_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert await get_schema_versions(manager) == {"business": version, "knowledge": 2}
        await require_current_schema(manager)
        async with engine.connect() as conn:
            assert await conn.scalar(projection_type) == "jsonb"
            assert await conn.scalar(text("SELECT count(*) FROM session_commands")) == 0
    finally:
        await drop_isolated_schema(schema, admin, engine)


@pytest.mark.parametrize("table,status", [("agent_runs", "running"), ("agent_inputs", "pending"), ("agent_turns", "waiting")])
async def test_plugin_upgrade_rejects_resumable_work_before_any_mutation(tmp_path, table, status):
    """待消费输入或可恢复 Turn 即使没有活动执行也不能升级。"""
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
                VALUES ('run',1,'thread','thread','agent','owner',:status,'turn','chat','web','chat','{}','{}','{}','{}',false)"""),
                {"status": status if table == "agent_runs" else "interrupted"},
            )
            await conn.execute(
                text("""INSERT INTO agent_inputs(id,thread_id,uid,agent_slug,kind,status,messages,attachment_file_ids,
                input_payload,source,channel,origin_metadata,created_at,cancelled_at)
                VALUES ('input','thread','owner','agent','follow_up',:status,'[]','[]','{}','chat','web','{}',CURRENT_TIMESTAMP,
                CASE WHEN CAST(:status AS VARCHAR)='cancelled' THEN CURRENT_TIMESTAMP ELSE NULL END)"""),
                {"status": status if table == "agent_inputs" else "cancelled"},
            )
        with pytest.raises(ValueError, match="排空"):
            await export_plugin_migration(manager, tmp_path / "review")
        async with engine.connect() as conn:
            assert await conn.scalar(text(f"SELECT status FROM {table}")) == status
        assert not (tmp_path / "review").exists()
        async with engine.begin() as conn:
            terminal = "cancelled" if table == "agent_inputs" else "completed"
            cancelled_at = ",cancelled_at=CURRENT_TIMESTAMP" if table == "agent_inputs" else ""
            await conn.execute(text(f"UPDATE {table} SET status=:status{cancelled_at}"), {"status": terminal})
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
