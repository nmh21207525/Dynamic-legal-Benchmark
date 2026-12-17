# 执行手册：themis/robustness-1217 之后的步骤（交给 Codex / GPT-6.3 执行）

**怎么用**：在你本机完整环境的仓库根目录启动 Codex（GPT-6.3），把下面这句话发给它：

> 按 `docs/03-runbook-themis-1217.md` 执行，从第 0 步开始。每一步做完按文末「回报格式」汇报；碰到任何一条「停止条件」立刻停下来问我；需要花钱的正式运行，命令准备好后交给我来确认，不要自己执行。

本手册只写要做什么、怎么做、做到什么算完成。改了什么、为什么改，见仓库根目录的 `CHANGES_themis-1217.md`。

---

## 背景

真实模型跑长程时出现三类中断，本分支的 A–D 四项改动分别对应：

| 问题 | 根因 | 本分支的改动 |
| --- | --- | --- |
| 004 压缩 62.71 秒后整场停止 | 请求进行中允许约 120 秒，事后核账只认 60 秒，于是把一个完整收到的压缩结果丢掉了 | A：已完成的压缩一律接受，只做记录；另设 600 秒上限，只中止还没返回的请求 |
| 律师 16 次回复因 30 秒超时作废 | 30 秒里包含中转排队、推理和网络时间，服务延迟被算成了律师弃权 | B：主实验 `TIMING="liveness-600s"`，每个窗口 600 秒，只防卡死；原 30 秒保留为 `stress-30s` 压力测试 |
| 五案最后一次请求在代理 READY 前失败，直接封案 | 请求还没发出去就失败，本可以安全重试，却当成了致命错误；一案出错还会停掉全部案子 | C：发送前失败一律可重试（仍最多 4 次）；一案出错只关本案；本地排队不算故障 |
| 离线 32 案全过，真实运行却必断 | 模拟回复是即时的，测不到延迟和压缩慢 | D：离线故障 `compact-slow`，压缩回复等 65 秒再返回 |

E（流断了以后重发、靠法庭的 `window_id` 去重）没有做，见第 7 步。

## 硬性规则

1. **分支**：只在 `themis/robustness-1217` 或从它新开的分支上工作。不要改 `main`，不要 force push。
2. **不提交敏感材料**：凭据、账号配置、授权文件、案件输入（题面、案卷、评分细则）、运行账本、模型原始回复，一律不进仓库（见 `README.md` 的「审阅边界」）。每次提交前跑 `git status` 和 `git diff --cached --stat` 自查。仓库要保持私有。
3. **花钱的运行由 nmh 本人授权**：凡是带 `--formal` 的命令，`--approval` 文件和 `--confirm` 都必须由 nmh 提供，你不能生成、猜测或复用旧的授权。准备好完整命令后停下，交给 nmh 执行或确认。
4. **不要新增 `AGENTS.md`**，也不要把本文件改名或复制成 `AGENTS.md`。律师智能体同样跑在 Codex 上，可能把它读进上下文，污染评测。
5. **冻结版本不动**：旧版本 `DC32-6152670c512112d4` 的锁和案件包保持原样；新版本单独生成。
6. **每步结束都跑一次单元测试**，必须全部通过：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

## 停止条件

出现下面任何一条，停下来问 nmh，不要自己绕过：

- 单元测试失败，或某个模块导入失败。
- 生成版本锁报错，尤其是 `case edition changed`、`wrong scope or source release`。
- 需要 `--formal`、授权文件或付费路由。
- 某个改动会把凭据或案件材料带进仓库。
- 真实运行中出现 `refuse_all`、所有案子同时停止，或者出现之前没见过的 `Stop` 原因。
- 花费超过 nmh 给定的预算。
- 本手册里的命令和你环境里的实际参数对不上。照着 `--help` 补齐参数可以，改变命令的含义不可以。

---

## 第 0 步：核对起点

```sh
git fetch origin
git checkout themis/robustness-1217
git log --oneline main..HEAD        # 应有 6 个提交：A、B、C、D、Release，以及本手册
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
python3 -c "import benchmark32 as b; print(b.TIMING, b.PROTOCOL)"
```

**完成标准**：

- 测试结果为 `OK`，至少 30 个测试。
- 最后一行打印 `liveness-600s dynamic.court.hybrid.32.native3.liveness-600s`。

## 第 1 步：把改动带进完整环境

本仓库是脱敏快照：路径改过，也没有控制层（`control/`、`core004.py`、`seal004.py`）、案件包和凭据。实际要在你本机的原环境里跑。

1. 在原环境的 git 仓库新建分支，例如 `robustness-1217`。
2. 把本分支相对 `main` 的改动作为补丁打上去：

```sh
git -C <本仓库> diff main..themis/robustness-1217 -- benchmark32 courtkit pilot004 transport MCP.json tests .gitignore > /path/to/themis-1217.patch
git -C <原环境仓库> apply --3way /path/to/themis-1217.patch
```

3. `LOCK.json` 不要照搬，第 3 步会重新生成。
4. 在原环境里跑单元测试。`tests/_support.py` 自带一个 `core004` 替身；原环境里有真实的 `core004` 也不影响。

**完成标准**：补丁无冲突地打上，原环境里单元测试全部通过。有冲突就停下，把冲突文件列给 nmh。

## 第 2 步：同步仓库外的控制层

本分支把计时版本从 `realtime-30s-effective-v2` 改成了 `liveness-600s-v3`，但控制层在仓库之外，需要手动同步。

```sh
grep -rn "realtime-30s" <原环境的控制层目录>
grep -rn "native_compression_timeout\|COMPRESSION" <原环境的控制层目录>
```

- `core004.CLOCK`：改成 `liveness-600s-v3`。
- `seal004.py`：对 `timing_version` 和 `lock['timing']['version']` 的检查，改成 `liveness-600s-v3`。
- 其余命中逐条判断。属于主实验的，改成新版本。专门给 30 秒压力测试用的，对应 `stress-30s` 档，那一档的版本名是 `realtime-30s-effective-v3`。
- 控制层里如果有逻辑把 `native_compression_timeout` 当作必然出现的停机原因，列出来给 nmh 看，不要自行删除。

**完成标准**：`grep -rn "realtime-30s-effective-v2"` 在控制层里不再有命中；改了哪些文件、哪几行，列表汇报。

## 第 3 步：重新生成版本锁，并重打案件包

旧锁的 `runtime`、`commit` 是按旧代码算的；本分支的 `LOCK.json` 只更新了 `protocol`、`timing` 和 `release`。

1. 先在原环境提交第 1、2 步的改动，拿到新的 40 位 commit 哈希。
2. 用本分支的 `LOCK.json` 作参照，派生新锁。`derive_subset_lock` 要求参照锁的 `timing` 与当前代码一致，所以参照物必须是本分支的锁，不能用旧锁：

```sh
python3 - <<'PY'
import json
from pathlib import Path
from benchmark32.config import derive_subset_lock, ROOT
from benchmark32.dc5_runtime import CASES as DC5
ref = json.loads(Path("LOCK.json").read_text())            # 本分支的 LOCK.json
commit = "<第 1 步得到的 40 位 commit>"
new = derive_subset_lock(ref, ROOT/"cases", sorted(DC5), commit)
Path("LOCK.json.new").write_text(json.dumps(new, ensure_ascii=False, indent=1))
print(new["release"])
PY
```

3. 检查无误后，把 `LOCK.json.new` 换成 `LOCK.json`，然后运行 `./bench.sh list`。这一步不应再报 `verified release or source lock missing`。
4. 重打案件包：包的 metadata 带有 `release` 和 `timing_sha256`，`packs.install` 会核对。先 `grep -n "timing_sha256" benchmark32/packs.py`，找到打包入口，按新 release 重打 `DC5` 里的案件，再用 `./bench.sh install` 安装。
   - 注意：这一版（004 修订版）的 `dc5_runtime.CASES` 取自 `authority.CASES`，只登记了 004，所以新锁和案件包都只覆盖 004。五案版里是 `("041","004","005","029","003")`。五案要等第 6 步再扩。
5. 只要报 `case edition changed`，就停下：说明本机案件包和参照锁记录的版本不一致，需要 nmh 决定以哪一份为准。

**完成标准**：

- `./bench.sh list` 正常列出已安装的案件。
- 新 release ID 已记录下来。
- 汇报中写明新旧 release 和 commit。

## 第 4 步：离线演练（不花钱）

先跑一遍无故障的 004 离线全流程，再跑一遍 `compact-slow`：

```sh
./bench.sh native-config --codex <codex 路径> --output <离线配置> [--bwrap <bwrap>] --compact-tokens 20000
./bench.sh study --experiment offline-004 --cases 004 --clients <离线配置>
./bench.sh study --experiment compact-slow-004 --cases 004 --clients <离线配置> --fault compact-slow --fault-case 004
```

参数以 `./bench.sh study --help` 为准。

**完成标准**：

- 两次都跑完全程，双评分都生成。
- `compact-slow-004` 中至少发生 1 次压缩，用时大于 60 秒，没有 `native_compression_timeout`。
- 可选对照：在旧版本上跑同一个 `compact-slow` 演练，应当以 `native_compression_timeout` 封案。

## 第 5 步：真实运行 004（花钱，由 nmh 授权）

1. 参照上一次真实 004 的命令组装新命令。路由、模型、评分器保持一致，换成新 release，实验名例如 `live-004-liveness600`。
2. **停下**，把完整命令交给 nmh，由他提供 `--approval` 和 `--confirm` 并执行。
3. 跑完后汇总下面这些数据：

| 指标 | 期望 |
| --- | --- |
| 运行是否完成，双评分是否都生成 | 是 |
| `window_timeout` 次数 | 0；不为 0 的，逐条列出用时，确认超过 600 秒，是真卡死 |
| `native_compression_timeout` 次数 | 0 |
| 压缩次数，每次用时 | 只记录 |
| 律师机会数、被采纳数 | 被采纳数应明显高于旧版的 21/37 |
| 每次模型请求的首个输出时间、总时长（`first_output_ns` 等） | 给出中位数、P90、最大值 |
| 发送前失败次数、重试次数、因重试用尽而关闭的次数 | 只记录；关闭次数应为 0 |
| 花费 | 如实列出 |

## 第 6 步：五案并行（花钱，由 nmh 授权）

这一版只登记了 004（见第 3 步第 4 条），所以五案并行要先扩案件范围：

1. 让 `dc5_runtime.CASES`（经 `authority.CASES`）覆盖五案：`041`、`004`、`005`、`029`、`003`。只改登记，不改案件内容。
2. 按第 3 步重新派生锁，重打并安装五个案件包，先跑一遍五案离线演练（参照第 4 步，`--cases` 填五案）。
3. 用同样方式组装五案真实运行的命令，`--cases` 填这 5 个案件，`--parallel 5`。**停下**，交给 nmh 确认后执行。

扩案件范围之前先问 nmh：用哪一版的五案输入，五案版和 004 修订版的案件包是否一致。

**完成标准**：

- 五案都跑完，都有成绩。
- 本地排队超时（`deadline`）只出现在重试计数里，没有导致封案。
- 没有出现 `refuse_all` 或所有案子同时停止。
- 汇报每案的被采纳率、超时数和重试数。

## 第 7 步（可选，单独评审）：E——流断了以后重发

现在流传到一半断开，会按 `unknown_execution_*` 封案。法庭一侧已经保证每个窗口只采纳一次提交：`agent_api.Window.request` 对重复请求返回 `closed_window`/`duplicate_id`。所以可以改成「模型请求至少一次，法庭提交恰好一次」。

涉及的位置：

- `benchmark32/agent_provider.py`：遇到 `e.uncertain`，并且本窗口还没有被采纳的提交时，重试，而不是 `Stop`。
- `transport/broker004.py`：`serve()` 里的 NO_REPLAY 检查。

**未经 nmh 同意不要动这一项。** 动之前，先写清楚对账语义，并设计离线用例：用 `--fault recover-wire` 和 `native-cut`，要求每个窗口在账本里只有一条被采纳的提交。

## 第 8 步（之后）：30 秒压力测试

需要单独测实时压力时：

1. 把 `benchmark32/__init__.py` 的 `TIMING` 改成 `"stress-30s"`。
2. 按第 3 步重新生成一套独立的锁和案件包，与主实验分开。
3. 同一时段、同一线路重复跑若干次，报告方差。

压力测试的结果不并入主实验的法律能力分。

---

## 回报格式

每一步完成后，按下面的格式汇报：

```
第 N 步：<标题>
做了什么：<实际执行的命令，按顺序>
结果：<关键输出原文，测试摘要、release ID、计数等>
是否达到完成标准：是 / 否（否的话写差在哪里）
问题和疑点：<没有就写「无」>
下一步：<准备做什么；如果需要 nmh 授权或决定，写清楚要他做什么>
```

全部完成后，附一张总表：每一步的状态、release ID、commit，以及第 5、6 步的关键指标。
