# 2026-12-17 稳健性修改（分支 themis/robustness-1217）

> 后续步骤（同步控制层、重新生成版本锁、离线演练、真实运行 004 和五案）写成了可以直接交给 Codex / GPT-6.3 执行的手册：[docs/03-runbook-themis-1217.md](docs/03-runbook-themis-1217.md)。

这次只改了 A–D 四项，E 没有动。每一项是一个提交，最后一个提交更新版本锁。所有验证都在离线环境里做，用的是假时钟和本机 socket，没有调用任何模型。

## 新版本标识

| 项 | 旧 | 新 |
| --- | --- | --- |
| `benchmark32.PROTOCOL` | `dynamic.court.hybrid.32.native3.realtime-30s` | `dynamic.court.hybrid.32.native3.liveness-600s` |
| `realtime.VERSION` | `realtime-30s-effective-v2` | `liveness-600s-v3` |
| `mcp_server.VERSION` | `court.mcp.v3.3.realtime-30s` | `court.mcp.v3.4` |
| `LOCK.json` release | `DC32-6152670c512112d4` | `DC32-3f7660f385fc963e` |

## A. 已完成的压缩响应一律接受（问题 3）

- **改了什么**：`realtime.py` 里，压缩用时只累计、只记录，事后不再因为累计超过 60 秒抛 `native_compression_timeout`。具体包括 `_resume` 和 `begin_api`，`verify_time` 也去掉了 60 秒上限。压缩请求进行中另设一个存活上限 `MAINTENANCE_INFLIGHT = 600` 秒，只用来中止还没返回的请求。`POLICY.native_maintenance` 改为 `client-compact-v2`，取值为 `cumulative_s=None`、`inflight_s=600`、`repeated_stall="record"`。
- **为什么**：压缩时间本来就不计入律师用时。原来请求进行中允许约 120 秒，事后核账却只认 60 秒，两者矛盾，结果把一个完整收到的响应丢掉了。

## B. 主实验 30 秒改为 600 秒存活超时，30 秒保留为压力测试（问题 2）

- **改了什么**：
  - `benchmark32/__init__.py` 新增 `TIMING` 开关：`"liveness-600s"` 是主实验，`"stress-30s"` 是原来的 30/180/300/600 秒，作为压力测试赛道保留。`PROTOCOL` 随开关变化。
  - `realtime.PROFILES` 写明两套时限。主实验的 interaction、written、closing_document、assessment 都是 600 秒。closing_document 也一起放宽，否则锁定文书反而比不锁定的时间少。
  - `outcome()` 和超时处理路径不变。
  - `realtime.py` 中两处硬编码的 `30*SECOND` 改为 `LIMITS["interaction"]*SECOND`。
  - 律师看到的时限改为由配置决定：法庭包里的 `decision_seconds` 现在取 `LIMITS`；系统提示和 `court_begin_document` 的描述不再写死 "30 seconds"，改为引用 `decision_seconds`。`MCP.json` 由 `CONTRACT` 重新生成。
- **为什么**：30 秒里大部分是中转排队和推理时间，会把服务延迟算成律师弃权。600 秒时触发的基本只会是真卡死。
- **切换到压力测试**：把 `TIMING` 改成 `"stress-30s"`，再按下文"版本锁"一节重新生成 LOCK，因为 timing 和 protocol 都会变。

## C. 发送前失败一律可重试，一案出错不再停掉全部（问题 1）

- **`dc5_diagnostics.eligible()`**：只要处于准备阶段（PREPARE），并且不属于 broker 自己的完整性检查（新常量 `INTEGRITY`：policy、intent_check、storage），原因也不是 `stopped`，就可以重试。仍受 4 次尝试上限约束。`deadline`（本地排队超时）、`unclassified` 和证书错误都包括在内。
- **`Broker.failure()`**：
  - 只有 `INTEGRITY` 阶段的失败才调用 `refuse_all`。
  - 其他原因，包括 SEVERE 和 unclassified，只在本案重试用尽后关闭本案。
  - 还没绑定身份的请求，如果是因为本案已经关闭而被拒（`stopped`），只关本案，不再停掉所有案子。
- **`Broker.serve()`**：本地容量排队最多等 `QUEUE_WAIT = 33` 秒，留在客户端等 READY 的 35 秒以内；超时就返回可重试的 NOT_SENT。28 秒准备预算从拿到两个容量信号量之后才开始算。
- **为什么**：一个字节都没写到上游的请求，重试不可能造成重复。原来排队超时、未登记的 errno 都会封案甚至停掉全部案子。

## D. 离线复现"压缩慢"（问题 3 的回归用例）

- **改了什么**：
  - `lab.FAULTS` 新增 `compact-slow`。在这种模式下，`local_http.Service` 收到原生压缩请求（无 tools）后真实等待 `COMPACT_SLOW = 65` 秒，再返回完整的摘要。
  - `bench.sh native-config` 新增 `--compact-tokens N`，只能用于离线配置，用来调低压缩阈值，让第一轮之后就触发压缩。
- **为什么**：原来的模拟回复是即时的，离线测不到这条路径。

## 怎么验证

单元测试只用标准库，不联网，在仓库根目录运行：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

各测试文件覆盖的内容：

- `tests/test_a_compaction.py`：用假时钟复现 62.71 秒的压缩，要求接受并通过 `verify_time`，60 秒以上的第二次压缩也照常接受；进行中超过 600 秒仍会中止。
- `tests/test_b_liveness.py`：35 秒的模型往返后时钟仍是 open；超过 600 秒仍会超时；`rt-advance` 的逻辑超时路径仍然存在；30 秒档可以切换回来。
- `tests/test_c_retry.py`：`fields()` 和 `eligible()` 的纯函数测试；`Broker.failure()` 用 `socket.socketpair()`、假 gate 和一个 `core004` 替身测试。
- `tests/test_d_compact_slow.py`：故障已登记，压缩请求会被延迟，回复仍然完整；离线阈值可以覆盖。
- `tests/test_release.py`：LOCK 的 timing 和 protocol 与代码一致，`MCP.json` 等于 `CONTRACT`。

同一组场景在 `main` 上的结果正好相反：A 抛 `native_compression_timeout`，B 抛 `window_timeout`，C 的 `eligible` 返回 False，D 的故障不存在。

D 的完整离线演练要在你本地有 Codex 0.177.4、已安装 004 案件包、版本锁能通过的环境里跑，并且走隔离上游。参考命令如下，参数请按你的环境补齐：

```sh
./bench.sh native-config --codex <codex> --output <新配置> [--bwrap <bwrap>] --compact-tokens 20000
./bench.sh study --experiment compact-slow-004 --cases 004 --clients <新配置> --fault compact-slow --fault-case 004
```

预期结果：改 A 之前这个演练应当以 `native_compression_timeout` 封案，改之后应当跑完全程。

## 没做的和需要你补的

1. **E 没做**（流中断后重发、靠法庭去重），留待单独评审。
2. **版本锁只更新了能在仓库里算的部分。** `LOCK.json` 的 `protocol`、`timing`、`release` 已更新（release 按 `config.verify_lock` 的公式重算）。`runtime` 和 `commit` 没动：快照里的文件路径做过脱敏，`runtime` 本来就和这份源码对不上。`main` 和本分支上运行 `./bench.sh list`，都同样停在 `verified release or source lock missing`，timing 检查本身是通过的。请在你未脱敏的环境里用 `config.derive_subset_lock` 或 `build_lock` 重新生成，填入真实的 commit 和 runtime。
3. **仓库外需要同步的地方**：
   - 控制层 `core004.CLOCK`，以及 `seal004.py` 里对 `timing_version` 和 `lock['timing']['version']` 的检查，仍然写的是 `realtime-30s-effective-v2`，要改成 `liveness-600s-v3`。
   - 案件包的 metadata 带有 `release` 和 `timing_sha256`（`packs.install` 会核对），需要按新 release 重新打包。
4. **已知限制**：
   - 技术等待预算 `TECH = 60` 秒没有改，本地排队时间仍然计入这个预算（`ledger.setup_deadline`）。客户端等 READY 的 35 秒（`dc5_channel`）也没有改，所以单次排队仍然不能超过约 33 秒，只是超时以后可以重试、不再封案。
   - 客户端主动取消（`stopped`）仍然会让 broker 关闭该案。
   - `serve()` 的这处改动没有单元测试，因为它需要账本和 `verify_intent`，只经过了代码审阅。
   - `rt-wall` 演练是真实等待 30.25 秒，只在 `stress-30s` 档才会超时。
   - 600 秒的 interaction 时限同样适用于法官、证人、陪审员等环境角色。
   - A 到 D 这几个中间提交上，LOCK 尚未更新，以最后一个提交为准。
5. **真实模型验证还没做。** 先真实跑一整场 004，要求 `window_timeout = 0`、`native_compression_timeout = 0`，并且双评分都生成。之后再五案并行跑一次，检查排队只计数、不封案。
