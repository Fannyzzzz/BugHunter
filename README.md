# BugHunter

基于测试驱动闭环的自动化 Python 代码修复 Agent 原型。它通过 OpenAI-compatible Function Calling 驱动代码检索、分页读取、局部编辑和 pytest 验证，并提供 FastAPI 控制台、Redis/RQ 任务队列、PostgreSQL 轨迹审计，以及 Docker/本地进程两种执行后端。

## 核心功能

- **RED → GREEN 修复闭环**：先复现问题，再修改源码并运行回归测试。
- **低上下文工具链**：代码搜索、150 行分页读取、唯一块替换、精简测试输出。
- **确定性护栏**：Python 语法门禁、未验证终止拦截、连续同错指纹熔断回滚。
- **异步任务平台**：FastAPI + Redis/RQ + PostgreSQL，支持幂等提交、SSE 进度流和控制台。
- **独立黑盒评测**：在干净工作区应用模型补丁与上游测试补丁，检查 FAIL_TO_PASS 和 PASS_TO_PASS。

## 架构

![BugHunter 系统架构](docs/assets/architecture.png)

## 环境要求

- Python **3.9+**、Git，以及 macOS/Linux 或其他兼容 POSIX 的环境；Windows 未测试。
- 本地教学演示不需要 Docker、模型 API Key 或外部数据库。
- 真实模型任务需要支持 Function Calling 的 OpenAI-compatible HTTPS 接口和有效凭证。
- 本地后端仅适用于**可信仓库**：它使用独立进程组和虚拟环境，但不提供文件系统或网络硬隔离。不可信代码请使用 Docker 后端。

## 快速开始：无 Docker、无 API Key

在仓库根目录执行：

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest tests -v
bughunter serve --local-dev
```

打开 <http://127.0.0.1:8000>。控制台内置两种教学模拟，会执行真实的工具、pytest 和 Git 回滚，但不会调用在线模型。

停止服务：在终端按 `Ctrl+C`。

## 使用真实模型修复任务

### 1. 配置模型

```bash
export BUGHUNTER_API_BASE="https://api.example.com/v1"
export BUGHUNTER_API_KEY="replace-with-api-key"
export BUGHUNTER_MODEL="your-model-name"
```

也可以在仓库根目录创建已被 Git 和 Docker 忽略的 `api_key.txt`：

```json
{"base_url": "https://api.example.com/v1", "api_key": "replace-with-api-key"}
```

模型名称可通过环境变量或 CLI 的 `--model` 设置。网关必须兼容 `/chat/completions` 和原生 `tools` 参数。

### 2. 选择执行后端

**可信仓库的本地后端**

首次运行前需要联网克隆评测仓库并创建独立测试环境，耗时和磁盘占用取决于网络及依赖：

```bash
python scripts/warmup_repos_and_venvs.py
```

然后运行单题示例：

```bash
bughunter solve \
  --id sympy__sympy-20442 \
  --repo sympy/sympy \
  --commit 1abbc0ac3e552cb184317194e5d5c5b9dd8fb640 \
  --problem "convert_to fails with orthogonal unit combinations..." \
  --backend local
```

**Docker 后端**

```bash
docker build -f docker/Dockerfile.py310-base -t bughunter-py310-base .
```

将单题命令中的 `--backend local` 改为 `--backend docker`。`auto` 是默认值，会在 Docker 可用时优先选择 Docker，因此建议学习或复现实验时显式指定后端。

任务结束后，补丁和轨迹写入 `runs/predictions/` 与 `runs/trajectories/`；这些运行产物默认不进入 Git。可查看已有轨迹：

```bash
bughunter inspect runs/trajectories/sympy__sympy-20442.json
```

## SWE-bench Lite 自定义 50 题评测

仓库包含一个从公开 SWE-bench Lite 筛选的 50 题子集，覆盖 5 个 Python 仓库；它不是官方完整 300 题榜单结果。数据说明见 [data/README.md](data/README.md)。

完成本地后端预热并配置模型后，运行新的在线对照实验：

```bash
bughunter eval --mode both --workers 4 --backend local
```

该命令会调用模型并产生 API 费用。`--limit 1` 可先运行一题，`--instance-id <id>` 可指定任务。

只有在本次本地已经生成对应补丁和轨迹后，才能使用 `--eval-only` 离线复评：

```bash
bughunter eval --mode both --workers 4 --eval-only --backend local
```

公开仓库不附带原始模型补丁与轨迹；缺少任何缓存时，命令会明确报错并退出，不会尝试调用模型。

### 历史实验摘要

同一模型 `kimi-k3.1-pro`、同一自定义 50 题子集上的一次历史对照结果：

| 指标 | Naive Baseline | BugHunter |
|---|---:|---:|
| Pass@1 | 9/50（18.0%） | 27/50（54.0%） |
| 文件定位命中率 | 17/50（34.0%） | 44/50（88.0%） |
| 见红复现率 | 0/50（0.0%） | 47/50（94.0%） |
| 非空补丁产出率 | 18/50（36.0%） | 48/50（96.0%） |

这些是特定模型、子集和实验配置下的汇总，不保证在其他模型或当前环境中复现相同数值。完整指标口径见 [最终对照报告](docs/evaluation/comparison_report.md)。

## 本地 Compose 开发环境

仓库提供 FastAPI、RQ Worker、PostgreSQL 和 Redis 的**本地开发编排**，不是可直接暴露公网的生产部署：

```bash
docker build -f docker/Dockerfile.py310-base -t bughunter-py310-base .
docker compose up --build -d
```

打开 <http://127.0.0.1:8000>。PostgreSQL、Redis 和控制台端口仅绑定宿主机回环地址；真实任务仍需在启动前设置模型环境变量。

当前接口没有用户鉴权，也未提供 TLS、生产级 Secret 管理或公网安全加固。GitHub Webhook 在未设置 `BUGHUNTER_GITHUB_WEBHOOK_SECRET` 时默认拒绝请求；仅在需要联调时配置该变量。

停止服务：

```bash
docker compose down
```

## 许可证与数据来源

- 项目代码采用 [MIT License](LICENSE)。
- 评测 Issue、提交和补丁来自公开上游数据集及开源项目，沿用其各自许可与声明，详见 [数据说明](data/README.md)。
- CI 配置位于 [.github/workflows/ci.yml](.github/workflows/ci.yml)，会在 Python 3.9 和 3.11 上运行测试。
