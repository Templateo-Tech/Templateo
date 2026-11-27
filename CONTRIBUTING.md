# 贡献指南

感谢参与 Templateo Engine！版权归属 **上海模力幻动网络科技有限公司**，
贡献即表示同意按 Apache-2.0 授权你的改动（见 LICENSE / NOTICE）。

## 好的切入点

1. **Skill 技能包**（最欢迎）：把垂直场景的剪辑经验固化成 `skills/` 下的技能包，
   参考 [docs/SKILL_SPEC.md](docs/SKILL_SPEC.md) 与 `skills/example-punchy-cut`。
2. **转场 / 特效**：`services/effects.py` 新增 XFADE 配方或时间窗事件实现。
3. **导出目标**：新的 NLE 工程格式（参考 `pr_export.py` / `jianying.py`）。
4. **性能与调度**：`job_queue` / `renderer` 的调度与编码优化。

## 开发约定

* 从主仓同步开源模块用 `python tools/sync_oss.py`；CI 用 `--check` 校验。
* **诚实降级**：任何可选依赖缺失时返回结构化不可用结果，禁止伪造输出。
* 正则/滤镜字符串一律写在文件里（不要在 shell heredoc 里拼，Windows 下会被转义吃掉）。
* 新增能力请带测试（`pytest`），并在 PR 里附一条真实出片验证记录（时长/命令/结果）。
* 提交信息：`feat: …` / `fix: …` / `docs: …` / `perf: …`。

## 行为准则

务实、友善、对事不对人。Issue 请附最小复现（素材可脱敏）。
