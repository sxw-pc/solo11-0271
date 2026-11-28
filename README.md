# Pod 安全终止宽限与连接排空庭

# 项目生成提示词：Pod 安全终止宽限与连接排空庭

面向服务网关与容器生命周期团队，实现一个离线可运行的云原生业务控制台。场景：滚动下线时协调入口摘除、存量连接、终止钩子和宽限截止，说明下线是否无损。边界：本地模拟连接与钩子回执，不向真实 Pod 发送系统信号。

使用 Python 3.11+ 标准库、SQLite、unittest；提供 `python -m draincourt` 单命令 CLI。每个命令以 SQLite IMMEDIATE 事务写入业务状态与不可变原始事件；相同业务身份和相同内容幂等，冲突内容拒绝；回放要从原始事件重建所有业务表并逐表比较。



三个独立命令：`python -m draincourt termination --db state.sqlite --fixture fixtures/termination_normal.json`, `python -m draincourt connection --db state.sqlite --fixture fixtures/connection_normal.json`, `python -m draincourt shutdown --db state.sqlite --fixture fixtures/shutdown_normal.json`。
回放 `python -m draincourt replay --db state.sqlite`；测试 `python -m unittest discover -s tests -v`。

The offline retry controller reserves capacity in fixed token epochs and records
independent attempt results, including observations that arrive in a later epoch.
Business callers choose the budget contract per service with a `policy` event:

- `carryover` (contract A) makes authorization cover the worst-case cost of every
  unsettled attempt from an older window. Each such attempt holds its original
  reservation against the current window; an exact result releases only that
  attempt's hold, and its actual spend stays charged to its source window.
- `isolated` (contract B, also the default for legacy databases) lets each window
  use its own capacity. Attempts and results from older windows neither refund,
  surcharge, nor queue anything in the current window.

Run the original trace, then the same synthetic attempts under each contract in
its own database.  `--contract` stamps the fixture's `epoch` events, so the
demo below needs no real network request:

```
python3 -m draincourt retryattempt --db retries.sqlite --fixture fixtures/retry_epochs.json
python3 -m draincourt retryattempt --db retries-a.sqlite --fixture fixtures/retry_epochs.json --contract carryover
python3 -m draincourt retryattempt --db retries-b.sqlite --fixture fixtures/retry_epochs.json --contract isolated
python3 -m draincourt replay --db retries.sqlite
```

`fixtures/retry_budget_contracts.json` holds the same acceptance trace for both
contracts side by side; select it with `--scenario carryover` or
`--scenario isolated`.

