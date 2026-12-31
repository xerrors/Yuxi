"""知识库错误类型。调用方可以按异常处理结果，无需加载执行器。"""


class KnowledgeBaseException(Exception):
    """知识库统一异常基类。"""


class KBNotFoundError(KnowledgeBaseException):
    """知识库不存在。"""


class KBNameConflictError(KnowledgeBaseException):
    """知识库名称冲突错误。"""


class KBIndexingError(KnowledgeBaseException):
    """入库失败的固定提示可供后台作业展示，不包含底层异常。"""

    public_message: str

    def __init__(self):
        """使用固定的可公开消息。"""
        super().__init__(self.public_message)


class KBEmbeddingModelMissingError(KBIndexingError):
    """知识库缺少向量模型。"""

    public_message = "知识库未配置 Embedding 模型，无法入库。请联系管理员修复模型配置后重试。"


class KBEmptyChunksError(KBIndexingError):
    """分块规则未产生可供检索的内容。"""

    public_message = "未生成任何分块，请检查正文和分块规则后重新入库。"
