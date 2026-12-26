"""按已消费的真实输入核对本人身份、后台收件与外发授权。"""

from sqlalchemy import select

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun

INBOX_ONLY_KEY = "inbox_only"


async def is_inbox_only(db, run: AgentRun) -> bool:
    """纯收件和由它登记的后续唤醒都不能代替本人委派或安排计划。"""
    if run.source == "assistant_wakeup":
        return INBOX_ONLY_KEY in (run.origin_metadata or {})
    return run.source == "assistant_inbox" and await direct_origin(db, run) is None


def is_web_request(origin) -> bool:
    """只有已验证的网页输入可以主动选择其他私聊。展示标签不参与授权。"""
    return (
        origin.source in DIRECT_INPUT_SOURCES
        and origin.source != "assistant_channel"
        and origin.channel == "web"
        and origin.api_key_id is None
    )


async def direct_origin(db, run):
    """Run 主来源可能是后台触发，以其输入批次中的第一条本人消息为准。"""
    return (
        await db.execute(
            select(AgentInput.source, AgentInput.channel, AgentInput.external_id, AgentInput.api_key_id)
            .join(Message, Message.source_input_id == AgentInput.id)
            .where(
                AgentInput.consumed_run_id == run.id,
                AgentInput.status == "consumed",
                AgentInput.uid == run.uid,
                AgentInput.thread_id == run.thread_id,
                AgentInput.app_id.is_(None),
                AgentInput.source.in_(DIRECT_INPUT_SOURCES),
                Message.role == "user",
                Message.run_id == run.id,
                Message.session_record_id == run.session_record_id,
            )
            .order_by(Message.id)
            .limit(1)
        )
    ).one_or_none()


async def is_web_batch(db, run) -> bool:
    """主动外发核对整批已消费输入。首条本人消息只决定回复地址和展示来源。"""
    batch_run_id = run.id
    if run.run_type == "resume":
        # 恢复命令本身不生成 Input；按执行顺序追溯本轮最近一次实际消费，不能仅凭继承的首条来源放行。
        batch_run_id = (
            select(AgentInput.consumed_run_id)
            .join(AgentRun, AgentRun.id == AgentInput.consumed_run_id)
            .where(AgentInput.turn_id == run.turn_id, AgentRun.execution_seq <= run.execution_seq)
            .order_by(AgentRun.execution_seq.desc())
            .limit(1)
            .scalar_subquery()
        )
    rows = await db.execute(
        select(AgentInput.source, AgentInput.channel, AgentInput.api_key_id).where(
            AgentInput.consumed_run_id == batch_run_id,
            AgentInput.status == "consumed",
            AgentInput.uid == run.uid,
            AgentInput.thread_id == run.thread_id,
            AgentInput.app_id.is_(None),
        )
    )
    origins = rows.all()
    return bool(origins) and all(is_web_request(item) for item in origins)
