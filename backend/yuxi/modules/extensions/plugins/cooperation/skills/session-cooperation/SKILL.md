---
name: session-cooperation
description: 创建协作会话、派发任务、交换消息和汇总结果。
---

# 会话协作

- 用 `create_session` 拆分独立任务。用可读的任务标题填写 `title`。成员不会继承父会话历史，任务说明要包含目标、资料和交付要求。同一项目共享工作目录，分工时避免同时修改同一文件。
- 用户提及 `@agent:<id>` 时，用 `list_agents` 确认可用配置。会话用 `thread_id` 寻址，可从派发回执、消息来源或 `list_sessions` 取得。联系父会话使用身份中的 `parent_thread_id`。
- 补充当前任务用 `send_message`。要单独收取结果，选 `mode="follow_up"`。需要对方知道进展时主动发消息。
- 用 `wait()` 汇总本轮创建和派发的任务。先看 `reason`，再用 `results` 中的答复或错误。还有任务未完成时可继续等。只关心指定会话当前轮次时用 `wait(thread_id=...)`。
- 回看某项工作用 `read_thread_messages(thread_id=..., input_id=...)`，也可用 `turn_id` 定位。
- 父会话结束后，成员仍会继续工作。需要停止某轮时用 `cancel_turn`。
