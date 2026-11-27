"""Templateo Engine —— 真人出镜短视频 AI 剪辑引擎（开源核心）。

能力面：
* 时间线逻辑   —— 分镜模型 / 转场配方栈 / 版本快照回滚
* FFmpeg 调度  —— 渲染 / 转码 / 防抖(libvidstab) / 调色(color-fx) / 重构图(PyAutoFlip)
* AI 剪辑封装  —— LLM 网关（双网关热备）/ ASR / TTS / 文案 / B-roll / 视觉评审
* 插件与 Agent —— Skill 技能包协议 + Agent 工序协议（外部可扩展）

版权：上海模力幻动网络科技有限公司。License: Apache-2.0。
"""
__version__ = "0.1.0"
