# Pod 安全终止宽限与连接排空庭

# 项目生成提示词：Pod 安全终止宽限与连接排空庭

面向服务网关与容器生命周期团队，实现一个离线可运行的云原生业务控制台。场景：滚动下线时协调入口摘除、存量连接、终止钩子和宽限截止，说明下线是否无损。边界：本地模拟连接与钩子回执，不向真实 Pod 发送系统信号。

使用 Python 3.11+ 标准库、SQLite、unittest；提供 `python -m draincourt` 单命令 CLI。每个命令以 SQLite IMMEDIATE 事务写入业务状态与不可变原始事件；相同业务身份和相同内容幂等，冲突内容拒绝；回放要从原始事件重建所有业务表并逐表比较。



三个独立命令：`python -m draincourt termination --db state.sqlite --fixture fixtures/termination_normal.json`, `python -m draincourt connection --db state.sqlite --fixture fixtures/connection_normal.json`, `python -m draincourt shutdown --db state.sqlite --fixture fixtures/shutdown_normal.json`。
回放 `python -m draincourt replay --db state.sqlite`；测试 `python -m unittest discover -s tests -v`。

The offline image registry stores digest-verified encoded layer bytes and ordered
platform manifests for controller nodes. Installation resolves the encoded layer
references and independently checks their decoded diff IDs. No registry is contacted.
Run `python -m draincourt images --db images.sqlite --fixture fixtures/image_bundle.json`.

## Image export packages

`python -m draincourt export --db source.sqlite --fixture fixtures/image_exports.json --out exports`
builds self-contained packages from the local synthetic layers only. A package is a
single JSON document (`format` `draincourt-image-export`, version 1) carrying every
distinct encoded blob it charges for, the ordered manifests, and an identity map from
the source manifest digest to the exported digest.

- `preserve` keeps both original manifest digests verbatim and therefore ships both
  distinct base encodings. When the budget cannot hold the full set the export returns
  `export_deferred` with `required_bytes`/`missing_bytes` and writes no package.
- `republish` may substitute an equivalent encoded object for a layer reference but
  rewrites every affected ordered reference and the resulting manifest digest, and
  records the source-to-exported identity (with per-position changed references).

`python -m draincourt import --db target.sqlite --package exports/` validates the whole
package first (encoded key, decoded diff ID, manifest identity, platform coverage,
budget) and rejects it as a unit on any missing or mismatched piece, so an empty
registry never ends up looking half-delivered. Imported bytes always come from the
package; it never reads the source database. `nodeimage install` then accepts the
exported manifests. Both registries replay from their own raw events.

