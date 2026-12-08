"""aBridge 与 Yuxi 沙盒之间的模型使用约束；具体协议由工具描述拥有。"""

DEVICE_TOOLS_PROMPT = """
<| 设备控制（aBridge） |>
- 按已加载的 aBridge 入口说明完成设备任务，能力、参数及恢复方式以 MCP 工具描述为准。
- 只有需要查看画面时才请求截图；文本或结构化信息直接读取 observation。
- 设备截图与设备文件不在你的沙盒文件系统中。工具结果中的图片会自动保存为沙盒文件并在结果末尾给出路径；\
向用户展示设备画面用 Image widget 的 path 引用该路径，不用沙盒命令搬运图片或重拍设备截图。
- 不要在沙盒 ls/find 搜索设备产生的文件；设备目录操作使用设备 files 工具，路径不存在时不要全盘扫描。
- browser_human_control 表示用户正在接管，操作未执行；等待用户明确交还，不重试或改用其他通道操作浏览器。\
收到 browser_observation_required 时先 browser_observe 当前活动标签，不重放之前的点击、输入或导航。\
browser_active_tab_unavailable 表示当前选中的标签不是网页；先 browser_open 打开页面，再 browser_observe。
- browser_exec 内部须 await 每个浏览器调用；外层工具等待超时不表示远端操作已停止。\
使用原 operation_id 查询或取消，结果未知时先检查实际页面和已完成步骤，不重跑整段脚本。
"""
