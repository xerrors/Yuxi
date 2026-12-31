from yuxi.modules.knowledge.base import KnowledgeExecutor
from yuxi.modules.knowledge.repositories.job_access import DocumentTask


class ReadOnlyConnectors(KnowledgeExecutor):
    """只读外部检索连接器基类。

    这类知识库只负责保存连接参数和执行 Query，不承载文档上传、解析、索引和文件预览能力；
    下方桩方法按基类业务流顺序排列，统一显式拒绝写路径。
    """

    requires_embedding_model = False
    supports_documents = False
    supports_document_read = False
    apply_chunk_defaults = False

    @staticmethod
    def _readonly_error() -> ValueError:
        return ValueError("只读检索连接器不支持该操作")

    async def parse_file(self, task: DocumentTask, **kwargs) -> dict:
        """只读连接器拒绝文件解析。"""
        raise self._readonly_error()

    async def index_file(self, task: DocumentTask, **kwargs) -> dict:
        """只读连接器拒绝文件入库。"""
        raise self._readonly_error()

    async def delete_file_chunks_only(
        self,
        kb_id: str,
        file_id: str,
        generation: int | None = None,
    ) -> None:
        """只读连接器没有本地文档投影。"""
        raise self._readonly_error()
