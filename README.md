# Dynamic Courtroom Benchmark

本仓库供获准的课题组成员审阅 DC32 的公共执行引擎，重点是原生 Agent 如何调用法庭工具、请求中断时如何对账，以及长会话压缩如何影响庭审。请保持仓库私有。

## 建议从这里开始

1. [004 原生压缩超时](docs/02-compression.md)　第一轮结束后，压缩用时 62.71 秒，超过独立的 60 秒上限。传输层收到完整响应体，尚无压缩就绪确认。请对照 [计时规则](benchmark32/realtime.py)、[原生回执](benchmark32/native_gateway.py) 和 [会话记忆](benchmark32/native_memory.py)。
2. [此前五案的通道故障](docs/01-channel.md)　对照 [五案代理](comparison/night_broker.py) 与 [004 修订代理](transport/broker004.py)，分析发送前失败的分类、复用条件和恢复边界。004 本次没有复现旧故障，真实触发后的自动恢复仍待验证。
3. [工具接口](benchmark32/mcp_server.py) 和 [庭审执行](benchmark32/worker.py)　检查行动权限、角色可见信息及程序如何采纳提交。主观评分逻辑见 [review.py](benchmark32/review.py)，客观评分逻辑见 [objective.py](benchmark32/objective.py)。

## 版本和目录

| 路径 | 范围 |
| --- | --- |
| [benchmark32](benchmark32)、[courtkit](courtkit)、[pilot004](pilot004) | 004 修订版公共引擎和法庭适配，DC32-6152670c512112d4，原提交 4ae64a4 |
| [MCP.json](MCP.json)、[LOCK.json](LOCK.json) | 原工具契约与版本锁，供核对协议及计时参数 |
| [transport](transport) | 修订后的代理源码，未附本机授权及运行控制入口 |
| [comparison](comparison) | 五案版 DC32-eb36d96a49107afa 的代理和通信源码，仅供对照 |
| [portability](portability) | 独立分支 186755f 的跨平台补丁与依赖清单，未合入上述引擎，尚未完成相应 Linux 真机验收 |
| [docs](docs) | 两份脱敏故障分析，已按本仓库位置调整文内链接 |

## 审阅边界

仓库取自 2026 年 12 月 17 日的组内交接副本。主目录收录该副本的 142 个公共引擎文件。没有收录案件输入目录、原始题面、逐案评分细则、账号配置、真实凭据、授权材料、会话、运行账本、模型原始回复或旧 Git 历史。源码中保留法庭适配逻辑及离线模拟用例。

这个快照用于静态代码审阅。原始运行环境使用 Python 3.12，公共入口要求 Python 3.11 及以上。交接副本的本机路径已做脱敏，原发布锁未重签。仅凭本仓库无法复现实验，也不能直接启动收费庭审。请勿用补丁覆盖引擎、修改版本锁或把原始案材和真实配置补入仓库。

## 讨论重点

- 在服务已返回但客户端未确认的情况下，核实哪些记录后可以复用已有压缩结果，避免重复请求？
- 如果无法准确区分服务排队和模型推理，是否应把 30 秒决策时限单列为实时压力测试？
- 如何区分完成庭审、获得可核验成绩和律师实际拥有的行动机会？
