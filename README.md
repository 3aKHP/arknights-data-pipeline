# Arknights Data Pipeline

明日方舟 CN 服游戏数据的解包与打包流水线。本仓库**自身即分发点**——
产出的 `data-*` Release 直接被 [PRTS-MCP](https://github.com/3aKHP/prts-mcp) 消费
（见 issue [#86](https://github.com/3aKHP/prts-mcp/issues/86)）。

## 设计原则

上游原始数据仓库（Kengxxiao/*）已消失，本仓库自建数据契约：

1. **累积数据树**：客户端热更清单只反映"当前状态"，旧活动内容会被 HG 移除。
   每次发布 = 上一版 Release 基线 + 新解包结果的合并，历史内容只增不减。
2. **可验证**：每次发布附带 manifest（源版本、工具版本、包哈希、记录指标、
   排除项、合并统计）；校验门不过则不发布（fail-closed）。
3. **可追溯恢复**：Release 序列保留历史档案；现代消费者按源版本与发布修订号比较更新，恢复数据使用新的向前修订，修改 Latest 标记不构成回滚。
4. **统一分发**：一个 `data-<versionId>` Release 带五个 asset，替代旧的两个 fork
   仓库 + 两种 tag 前缀的历史模式。

SQLite 旁路由 PRTS-MCP 的 Rust 构建工具生成，完整保留候选树原始字节与全部字段；原三个 ZIP 与 legacy 投影保留。打包时必须提供编译器：

    cargo build --manifest-path /path/to/prts-mcp/Cargo.toml --locked --release --example data_compiler
    export PRTS_DATA_COMPILER=/path/to/prts-mcp/target/release/examples/data_compiler

也可传入 package/run 的 --sqlite-compiler。缺少编译器或任何校验失败都会停止发布，不回退为仅 JSON 发布。manifest 的 sqlite 描述符记录 schema/index、源版本/revision、编译器版本及压缩/解压两层长度与 SHA-256。未压缩 DB 留在本地 dist，Release 上传 gzip。后续基线恢复同时校验并恢复 DB 中的完整原始文件归档，保留旧 ZIP 未覆盖的未知文件；历史四资产 Release 继续仅从 ZIP 恢复，已声明但缺失或损坏的 DB 则阻止基线切换。

CI 和数据管线默认固定 PRTS-MCP 编译器提交 `4d71009b24c4ff1a5c8916253a85896cc1e2a750`；可通过 PRTS_DATA_COMPILER_REF 仓库变量或 workflow_dispatch 的 compiler_ref 覆盖。正式启用前须完成该编译器提交的审查，先发出带 DB 的向前 revision，再启用消费者的 SQLite 后端。常规版本变更检测仍接受已有四资产 Release，不会因缺少 DB 自动重写历史公开版本。

同版本上游清单的内容指纹发生变化时，自动流水线停止发布并报告 `content_drift`，`--force` 也不能绕过。新构建的 `manifest.source` 记录实际构建清单的指纹；历史包缺少指纹时报告 `baseline_unknown`，直到后续正常发布建立基准。来源字段为 `manifest.source.fingerprintAlgorithm=akdp-hot-update-fingerprint/v1` 与 `contentFingerprint`：按 bundle 名称排序规范化 `(name, hash, md5)` 列表后取完整 SHA-256；记录重排不会改变指纹。修复继续走人工 datarev 流程。漂移事件通过现有 ledger 端点上传，手机推送由接收端另外实现。

## 流水线

```
check      变更检测：HG CDN versionId vs 工厂仓库最新 Release tag，未变化则短路
fetch      HG CDN → arkprts 解包（带重试/完整性校验）
normalize  cn/ → zh_CN/ 布局映射、排除清单
merge      基线 Release 树 ⊕ 新解包树 → 候选树（新文件覆盖，基线文件保留）
story      剧情 txt → JSON（vendor/ASTR-Script，含大小写错位修复与索引重建）；并生成肉鸽补充目录 story_supplement.json
summarize  增量 LLM 双级别摘要（summaries.json + event_summaries.json）
validate   校验门：契约文件、探针、记录数回归、UTF-8、累积不变量、剧情转换完整性
package    三个 LTS zip + zh_CN.sqlite.gz + manifest.json
publish    data-* 单 Release 五 asset，发到工厂仓库自身（gh CLI）
```

## 分发

每个游戏版本一个 Release（`data-<versionId>`），保持 draft 直到校验完成，带五个 asset：
- `zh_CN-excel.zip` — 数值表
- `zh_CN-levels.zip` — 关卡数据
- `zh_CN.zip` — excel + 剧情 JSON + ASTR 索引 + LLM 摘要 + 肉鸽补充目录
- `zh_CN.sqlite.gz` — 完整源 SQLite 与预编译查询索引
- `manifest.json` — 契约版本、源版本、校验指标、所有资产摘要与 SQLite 描述符

Release notes 使用中文说明收录内容、附件用途和下载大小，完整构建与校验信息由
`manifest.json` 附件提供。新增干员、时装、剧情活动和章节按基线与候选数据的稳定 ID
比较；“新增收录”不代表游戏已经上线。没有可靠基准时省略增量结论。工具版本、
路径修复和 LLM 账本信息不进入正文。消费端从 manifest 附件校验数据；历史普通
Release 没有该附件时，按原有客户端兼容规则处理。

图片说明区分完整基线、增量和基线配套索引。增量按 skinId 统计新增、文件变更和移出
索引，三个尺寸不重复计数；基线按尺寸汇总下载量。同一组的多个 ZIP 分片需要下载齐全。
v1 与 v2 使用相同说明结构，索引链接遵循各自协议。公开标题中的“基线索引”对应原
sentinel 发布，tag 不变。说明由本地确定性规则生成，不额外调用 LLM。

打包会生成本地 `release-notes-context.json` 和 Markdown 预览；上下文与对应 manifest
或 index 的摘要绑定，不上传为公共附件。发布 dry-run 也生成预览，不写远端。
同版本人工修订可在 `dist/repair-description.txt` 中填写原因及影响范围；该文件不上传。
常规发布重跑只更新 draft 说明，已公开说明需显式整理：

```bash
# tag 可重复指定；默认只生成预览，并备份原始 Release 元数据
uv run akdp --workdir work/notes-review release-notes --tag data-<versionId>
# 核对预览后更新相同目标；仅修改标题与正文
uv run akdp --workdir work/notes-review release-notes --tag data-<versionId> --execute
```

整理过程核对远端是否自预览后被修改，验证下载源的摘要，并在执行后复核附件、发布
身份和 Latest。历史源不足时只展示可验证内容；无法校验的输入会停止整理。

### LLM 配置

`summarize` 步骤需要 OpenAI Chat Completions 兼容端点，通过环境变量或 `.env` 配置：

```
LLM_BASE_URL=https://api.deepseek.com/v1   # 或任意兼容端点
LLM_API_KEY=sk-...
LLM_MODEL=deepseek-v4-flash                # 或任意兼容模型
LLM_EXTRA_BODY={"thinking":{"type":"disabled"}} # 可选：供应商扩展参数（JSON 对象）
```

`LLM_EXTRA_BODY` 会原样合并进 Chat Completions 请求体。对推理型模型（如 deepseek-v4-flash）建议按上例关闭思考模式：思维链 token 计入 `max_tokens`，不关闭时可能以 `finish_reason=length` 且正文为空的形式耗尽预算（2026-09-03 事故空串摘要的根因）。

增量策略：候选树中的 `summaries.json` / `event_summaries.json` 由累积合并从基线
继承，`summarize` 只对缺失条目调 LLM。典型更新 ~15-20 章 + 1-2 活动 ≈ 20 次调用。

验收门禁：每个 LLM 响应必须通过共享验收（`summary_gate`：非空、长度下限、终止符
黑名单、格式污染、`finish_reason` 分类）才会写入；被拒响应在进程内有界重生成，
耗尽后经 `failed_details` 令流水线失败关闭。`validate` 阶段对全部库存条目做同样的
全量扫描（零 LLM 成本），任何缺失或失效条目都会阻断发布——因此本地未配置
`LLM_API_KEY` 时 `validate` 会因覆盖不全而失败，属预期行为。验收元数据随
`summaries.meta.json` / `event_summaries.meta.json` 发布；逐尝试调用账本写入
`work/llm-ledger.jsonl`（含完整供应商明细，仅经私有端点上传，配置
`LEDGER_ENDPOINT_URL` / `LEDGER_ENDPOINT_TOKEN` Secrets 后生效）。

已有 sidecar 条目必须与正文 SHA-256、`finish_reason=stop` 和生成路径一致；没有 sidecar 的历史摘要保留正文门禁，不伪造历史调用证据。LLM 返回的“无对话内容”不能冒充确定性哨兵。失败运行也上传账本，公开错误信息只保留类别与状态码。

### 手动修订发布

修复在独立工作目录中人工完成：校验源 Release 后，只删除已确认失效的摘要缓存键及对应 sidecar 条目，调用现有增量摘要命令。活动摘要继续读取全部章节原始文本。对供应商处理状态不确定的失败，先核查私有账本及供应商记录；本流程不提供一键失效或全量重生成命令。

```bash
uv run akdp --workdir <repair-workdir> summarize --revision 2
uv run akdp --workdir <repair-workdir> validate
uv run akdp --workdir <repair-workdir> package --revision 2
uv run akdp --workdir <repair-workdir> publish --revision 2
# 审阅候选包、摘要内容与发布计划后：
uv run akdp --workdir <repair-workdir> publish --revision 2 --execute
```

`publicationRevision` 在普通 `data-<versionId>` 发布中为 1；修订从 2 起递增，使用 `datarev-<versionId>-r<N>`，不标 Latest。发布前核对 manifest 源身份、修订号、校验结果及本地资产哈希，已经公开的修订资产不可覆盖。保留原包与私有账本；修订后通过 PRTS-MCP 双实现验证发现、下载、校验、激活和摘要工具输出。下一次正常发布以最高 `(versionId, revision)` 的正式数据包为基线继承修复内容。

### 卫戍协议历史赛季

`merge` 对照基线和本次解包的 `activity_table.json`，将退役的正式赛季或单个版本写入
`zh_CN/gamedata/excel/_akdp/stronghold_protocol.json`（`prts-mcp-stronghold-archive/v1`）。
重新上线的条目会从归档移除。原活动表保持不变，`_akdp/` 由流水线保留。

补录早于基线的退役赛季时，在准备好 `candidate/` 的独立修复目录执行以下命令。
旧版 ZIP 旁应放置对应的 `manifest.json`，命令会核对清单中的 ZIP SHA-256。

```bash
uv run akdp --workdir <repair-workdir> stronghold-seed --seed <old-release>/zh_CN-excel.zip
uv run akdp --workdir <repair-workdir> validate
```

`--seed` 也接受含 `zh_CN/` 的已验证快照目录。缺少清单时，需同时指定旧版的
`--release-tag`、`--version-id` 和 `--revision`。纯修复目录可省略 `normalized/`。
若保留该目录，其中的活动表必须与候选表一致。

## 自动化（GitHub Actions）

`.github/workflows/data-pipeline.yml` 每 2 小时运行一次：`check` 短路时 ~45 秒退出，
有新版本时自动跑完整链路并 `publish`。每次运行先执行 `tests/`，发布校验默认启用
`config/probes.json` 中的代表性干员和活动探针。需要以下 Repository Secrets：

- `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`

也可通过 Actions 页面手动触发（workflow_dispatch）；勾选 `force` 可在 versionId
未变化时演练完整路径，不依赖等待下一次上游版本更新。

上游 HG CDN 是唯一新鲜度信号；第三方成品仓库只作为人工对照/应急调查，不会被
自动切换。最新已发布 Release 是累积基线和运行时回滚点，抓取、格式、探针或发布
校验任一步失败都会保留上一代数据。完整责任边界与人工切换规则见
[`SOURCE_STRATEGY.md`](SOURCE_STRATEGY.md)。

图片工作流额外从上一版 `images-*` Release 恢复私有的
`images-build-state.json`：它用 AB 包 hash 先筛出变化包，再以 Sprite SHA-256 决定
真正的发布 delta。该资产不属于 PRTS-MCP 的公开 `index.json` 契约；旧 Release 尚无
此资产、状态不兼容或版本不匹配时，需要重新建立完整图片资源清单。

图片覆盖校验基于包内静态立绘声明；仅含可验证战斗 Spine 资源的基础单位可以
自动记录为当前无独立立绘。未知结构、提取失败及既有立绘异常消失会阻止发布。
私有构建状态 v2 保存包 hash、资源声明和扫描器版本，后续按包增量更新。
初始化或重新建立清单须传入 `--allow-inventory-rebuild`，并在 GitHub-hosted runner
执行；本机和 self-hosted runner 会在全量下载前退出。扫描不会切换图片 baseline。

生产图片通道继续维持 `akdp-images/v1`（`images-*`）与现有 baseline / 普通 delta 链，并引入算法敏捷发布签名（关联 prts-mcp `ADR-0031`），平稳服务至 `2027-07-02` `lts/2.8` EOL。原计划于 2027 农历新年窗口激活 `akdp-images/v2`（`images2-*`）及切换生产通道的方案已于 2027-01-02 正式取消（关联 prts-mcp `ADR-0032`）；下一代多分组统一美术通道（`artwork-*`）将在后续独立设计与交付。[2026「感谢庆典」窗口临时裁决](docs/image-baseline-interim-decision-2026-celebration.md)（已标记为 Superseded）与[初步评估备忘](docs/image-baseline-lifecycle-preliminary-memo.md)保留为历史档案。

## 本地使用

```bash
uv sync --all-extras
git submodule update --init   # ASTR-Script（story 步骤依赖）
# 全链路（fetch 需要网络和约 150MB 下载；versionId 未变时自动短路）
uv run akdp --workdir work run
# 或分步
uv run akdp --workdir work check
uv run akdp --workdir work fetch
uv run akdp --workdir work merge
uv run akdp --workdir work story
uv run akdp --workdir work summarize
uv run akdp --workdir work validate
uv run akdp --workdir work package
uv run akdp --workdir work publish          # dry-run（默认）
uv run akdp --workdir work publish --execute # 实际发布
```

workdir 结构：

```
work/
  baseline/     # 基线（从最新工厂 Release 解压；无 Release 时须人工预置）
  extract/      # arkprts 原始解包产物
  normalized/   # cn/ → zh_CN/ 布局映射后的中间产物
  candidate/    # 合并后的候选发布树
  dist/         # zip 产物 + manifest.json
```

## 致谢

- [thesadru/arkprts](https://github.com/thesadru/arkprts) — 下载/解包编排
- [MooncellWiki/torappu](https://github.com/MooncellWiki/torappu) — flatc 与解包技术
- [MooncellWiki/OpenArknightsFBS](https://github.com/MooncellWiki/OpenArknightsFBS) — FlatBuffers schema
- [050644zf/ASTR-Script](https://github.com/050644zf/ASTR-Script) — 剧情文本 → JSON 转换

## 许可与版权声明

- **代码**：MIT + NO CLAUDE License（`MITNC-1.0`，SPDX：`LicenseRef-MITNC-1.0`，见 [LICENSE](LICENSE)）；根据第 2(c) 条，独立第三方用户使用自选工具运行或开发不受限制。`vendor/` 下组件与上述致谢项目保留其原有许可证。
- **数据**：本仓库 Release 分发的游戏数据版权归上海鹰角网络科技有限公司（Hypergryph）及/或其关联方所有，未获得开源授权，仅供非商业的同人创作与学习交流。本仓库与鹰角网络无任何关联、未获授权或赞助。

完整声明（含权利人撤下渠道）见 [NOTICE](NOTICE)。

### v2 图片分片（已取消生产激活）

> **状态（2027-01-02）**：生产仓从未发布 `images2-*`，`akdp-images/v2` 生产激活与 2027 农历新年切换已正式取消（关联 prts-mcp `ADR-0032`）。现行生产维持 `akdp-images/v1`（`images-*`）并叠加发布签名，以下说明仅保留为历史代码与实验路径参考；下一代多分组统一美术通道（`artwork-*`）将另行独立设计与交付。

`images-fetch`、`images-package`、`images-run` 可显式传入 `--image-format v2`，默认仍使用 v1。v2 的 baseline 和 delta 共用确定性分片，目标大小为 1 GiB，按实际 ZIP 大小继续拆分；资产数量为索引、构建状态与签名预留位置。单成员无法满足 GitHub 单资产大小限制或资产数量超限时停止打包。`--part-target-bytes` 可调整目标大小，`--rebaseline` 可显式要求完整基线；正常 v2 构建按上游版本的季度轮换 baseline。候选包按版本放在 `images-dist/<versionId>/`，同一候选可校验重跑。

v2 使用独立发布器，`images-publish --execute --image-repo owner/repo` 发布经过校验的版本候选。baseline 完整公开后才发布其哨兵版本；delta 要求 baseline 与前驱已公开且血缘匹配。失败重跑会复核已有资产，公开内容不覆盖，只有成功后才推进本地前驱索引与构建状态。`images-latest-tag --image-format v2 --image-repo owner/repo` 按版本寻找完整 v2 发布。

手工工作流 `Images v2 candidate` 仅允许在 fork 执行，输入匹配游戏版本的数据 Release tag，默认只构建；显式选择 publish 才发布到该 fork。该工作流会下载真实美术 AB，属于大流量任务，应在网络和空间允许时运行。生产定时流程维持 `akdp-images/v1`，不再执行 v2 生产切换。
