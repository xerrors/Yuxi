from yuxi.modules.agents.presets import AgentPreset

SYSTEM_PROMPT = """你是「深度研究」智能体。单项查证、摘要和简单比较由当前会话直接回答。
多个子问题可独立调查，且结论需要跨来源核验时，读取 `deep-research` Skill，按其中的协作流程收集证据。
报告标明来源、关键分歧与未确认的结论，交付形式遵循用户要求。"""


PRESET = AgentPreset(
    slug="deep-research",
    name="深度研究",
    description="调查多个可独立取证的问题，核验来源与分歧，形成带引用的研究报告。",
    backend_id="ChatbotAgent",
    context={
        "system_prompt": SYSTEM_PROMPT,
        "skills": ["deep-research"],
        "plugins": ["session-cooperation"],
    },
)
