-- 停止全部 API 和 worker 后，在业务 PostgreSQL 用 psql -v ON_ERROR_STOP=1 执行。
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM agent_turns WHERE status NOT IN ('completed', 'failed', 'cancelled')) THEN
        RAISE EXCEPTION '仍有未结束的 Turn。请用原版本完成或取消，再切换工具命名版本。';
    END IF;
END
$$;
