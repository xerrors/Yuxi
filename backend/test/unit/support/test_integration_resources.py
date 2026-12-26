"""共享环境清理失败时，独立管理资源的集成用例仍须执行。"""

pytest_plugins = ["pytester"]


def test_shared_cleanup_failure_only_blocks_shared_tests(pytester):
    """在同一 pytest 进程复现先遇到共享目录冲突、再运行自管测试的顺序。"""
    pytester.makeini("""
        [pytest]
        asyncio_default_fixture_loop_scope = function
        markers = self_managed_resources
    """)
    pytester.makeconftest("""
        import pytest
        from test.integration.conftest import prepare_integration_resources

        @pytest.fixture(scope="session")
        def shared_api_resources():
            raise RuntimeError("overlapping workdir")
    """)
    pytester.makepyfile("""
        import pytest

        def test_shared():
            pytest.fail("共享资源校验失败后不得进入测试正文")

        @pytest.mark.self_managed_resources
        def test_isolated():
            pass
    """)
    result = pytester.runpytest("-q", "--tb=short")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*RuntimeError: overlapping workdir*"])
