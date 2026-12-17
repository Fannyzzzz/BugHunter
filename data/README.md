# 评测数据说明

本目录仅包含 `swebench_lite_50.jsonl`：从公开 [princeton-nlp/SWE-bench_Lite](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite) 筛选的自定义 50 题子集，用于 README 所述历史对照实验和新的在线评测。

每行包含任务标识、仓库、`base_commit`、Issue 文本以及上游 `test_patch` / `gold_patch` 等字段。求解阶段只向 Agent 提供 `problem_statement` 和仓库代码；`test_patch` 与 `gold_patch` 仅供独立黑盒评测或任务校验使用。

这些 Issue 文本、提交记录与补丁并非本项目创作。上游数据集及各开源项目的许可证和声明仍然适用；本项目的 MIT License 不改变第三方内容的许可。

本目录不包含被测项目完整源码、模型 API 凭证或本地模型运行轨迹。
