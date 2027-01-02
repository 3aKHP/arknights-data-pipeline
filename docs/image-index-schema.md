# Image Index Schema & State Lifecycle (Frozen)

日期：2026-08-06 · 关联：issue #1 Phase 3C/D

本文档冻结 `index.json` 的最终 schema 和管线各阶段的状态生命周期。
PRTS-MCP 消费端以本文档为准，不以 A/B 阶段的中间产物为准。

## 1. index.json 最终 schema

```json
{
  "schemaVersion": "akdp-images/v1",
  "baselineVersion": "26-06-01-12-00-00_abc123",
  "currentVersion": "26-08-03-23-34-20_a745fc",
  "shards": {
    "chararts-original": "images-baseline-chararts-original-26-06-01.zip",
    "chararts-large": "images-baseline-chararts-large-26-06-01.zip",
    "chararts-preview": "images-baseline-chararts-preview-26-06-01.zip",
    "skinpack-original": "images-baseline-skinpack-original-26-06-01.zip",
    "skinpack-large": "images-baseline-skinpack-large-26-06-01.zip",
    "skinpack-preview": "images-baseline-skinpack-preview-26-06-01.zip"
  },
  "artworks": {
    "char_002_amiya#2": {
      "kind": "base",
      "sinceVersion": "26-06-01-12-00-00_abc123",
      "shard": "chararts",
      "original": {
        "file": "char_002_amiya#2.original.png",
        "w": 2072, "h": 2232,
        "bytes": 3529229,
        "sha256": "95252140..."
      },
      "large": {
        "file": "char_002_amiya#2.large.png",
        "w": 951, "h": 1024,
        "bytes": 1096810,
        "sha256": "0e8bd3ca..."
      },
      "preview": {
        "file": "char_002_amiya#2.preview.png",
        "w": 238, "h": 256,
        "bytes": 108746,
        "sha256": "0012711c..."
      }
    }
  }
}
```

### 字段定义

| 字段 | 级别 | 说明 |
|---|---|---|
| `schemaVersion` | root | `"akdp-images/v1"`；PRTS-MCP 校验此值，不匹配则拒绝 |
| `baselineVersion` | root | 当前 baseline 对应的 versionId；客户端据此判断是否需要下载新 baseline |
| `currentVersion` | root | 本索引对应的 versionId（= delta Release tag 后缀） |
| `shards` | root | baseline 分片文件名；key = `"<shard>-<variant>"`（6 个分片：chararts-original / chararts-large / chararts-preview / skinpack-original / skinpack-large / skinpack-preview） |
| `artworks` | root | skinId → 艺术品条目的映射 |
| `kind` | artwork | `"base"`（无 `@`）或 `"skin"`（有 `@`） |
| `sinceVersion` | artwork | 该艺术品首次出现的 versionId；客户端据此判断需要哪些 delta |
| `shard` | artwork | `"chararts"` 或 `"skinpack"`；baseline 分片归属 |
| `original`/`large`/`preview` | artwork | 三档变体；每档都包含 `file`/`w`/`h`/`bytes`/`sha256` |
| `file` | variant | 相对于 zip 根的文件名；客户端用此名在本地目录查找 |

### 不在本 schema 中的字段

- `skinName` / `skinGroupName` / `description` / `obtainApproach` — 语义字段，PRTS-MCP 从 gamedata excel 表 join
- `charId` — 可从 skinId 推导（`#`/`@` 前的 charId prefix），或从 skin_table 查
- `drawerList`（画师）— 同上

## 2. 状态生命周期

管线有四个数据位置，各有不同的生命周期：

```
images-cache/          persistent canonical store (跨运行保留)
  *.ab                 AB 包原始字节；hash diff 的基础
  hashes.json          上次成功下载的 bundle hash map

images-out/            per-run staging (每次运行重建)
  *.original.png       Phase A 提取产物
  *.large.png          Phase C 变体产物
  *.preview.png        Phase C 变体产物
  index.json           Phase B+C 产物（全量快照）

images-prev/           previous index (跨运行保留)
  index.json           上一版发布的索引；diff 的基础
  images-build-state.json
                       上一版私有构建状态；包级 hash 与 Sprite 候选来源

dist/                  per-run packaging output
  images-delta-*.zip   delta 包
  index.json           嵌入 delta 的全量索引副本
  images-build-state.json
                       随图片 Release 发布；仅供下一次工厂构建恢复
```

### 2.1 per-run staging (`images-out/`)

每次 `images-extract` 运行时**清空并重建**（已有实现：`for f in out_dir.glob("*.png"): f.unlink()`）。
`images-index` 和 `images-variants` 在此目录上操作，产出 `index.json`。
运行结束后，`images-out/index.json` 是**当前版本的完整快照**。

### 2.2 local cache (`images-cache/`)

本地连续运行时，`images-cache/` 可保留 AB 包和 `hashes.json`，减少重复下载。
但 GitHub-hosted Runner 是临时环境，不能把它当作 CI 的持久性边界；工作流不会
恢复约 2 GB 的完整 AB 缓存。

CI 的持久增量边界是随上一版 `images-*` Release 发布的
`images-build-state.json`。它不是 PRTS-MCP 消费契约，包含：

- 当前艺术 AB 的 `bundle path -> hash`，用于先做包级变更检测；
- `bundle path -> candidate skinId[]`，包括当时尚未在 `skin_table` 有效的候选；
- 上一版有效 skinId 集合。

新 Runner 只下载 hash 已变的包，以及新近变为有效的 skinId 所在的未变包；之后只
提取/缩放受影响 Sprite，并把结果合并进上一版的公开全量索引。状态资产缺失、schema
不兼容、或它与上一版 `index.json` 的 versionId 不一致时，必须回退到全量构建；不能
发布猜测得到的部分索引。

### 2.3 previous public index (`images-prev/`)

`images-prev/index.json` 是**上一次发布的索引**——即上一次成功运行后从
`images-out/index.json` 拷贝而来。它提供 `compute_delta()` 的 previous 参数。

- 首次运行：`images-prev/` 不存在 → `compute_delta(current, None)` → 全部 added
- 后续运行：`compute_delta(current, prev)` → 只有新增/变化的 skinId 进 delta

在 Phase D 发布成功后，`images-out/index.json` 拷贝到 `images-prev/index.json`。
同一时刻才推进 `images-build-state.json`；发布或资产校验失败不得推进任一状态。

### 2.4 sinceVersion 语义

`sinceVersion` 记录一个艺术品**首次出现在哪个版本**：

- 首次运行（无 prev）：所有条目 `sinceVersion = currentVersion`
- 后续运行：
  - **added** 集合的条目：`sinceVersion = currentVersion`
  - **unchanged** 的条目：`sinceVersion` 从 prev index 继承
  - **changed** 的条目（sha256 变了）：`sinceVersion` 保持原值（首次出现的版本不变，但文件内容更新了）

客户端据此判断：对于本地 baseline 之后、currentVersion 之前的版本，需要下载哪些 delta。

### 2.5 删除语义

当皮肤从 `skin_table.json` 中移除时：
- 该 skinId 不在当前 `valid_skin_ids` 中
- `images-extract` 不会为其生成 PNG（已被过滤）
- `images-index` 不会为其创建条目
- `compute_delta()` 将其放入 `removed` 集合
- Phase D 的 delta 包**不包含**该文件，但 index 中也**不再有条目**
- 客户端侧：索引中不存在的条目 = 该艺术品不再可用；客户端可以选择保留或删除本地文件

**注意**：干员立绘几乎不会被删除（HG 不会移除已有干员），所以 `removed` 集合
在实践中极少非空。但管线必须正确处理这种情况。

### 2.6 原子写入

- `index.json`：先写临时文件 `index.json.tmp`，然后 `os.replace()` 原子替换
- delta zip：同样先写临时文件再 rename
- `images-prev/index.json`：发布成功后才拷贝，确保失败的运行不会污染 diff 基础

## 3. 变体规范

| 变体 | 最长边上限 | 缩放算法 | 放大策略 |
|---|---|---|---|
| `original` | 无（原图） | 不缩放 | — |
| `large` | 1024 px | Lanczos | 不放大；原图更小时直接复制 |
| `preview` | 256 px | Lanczos | 不放大；原图更小时直接复制 |

三档均为 PNG 格式。WebP 等其他格式留作未来优化（见 issue #4）。

每个变体的元数据必须包含全部五个字段：`file`、`w`、`h`、`bytes`、`sha256`。

## 4. Phase D 对 index 的补充

Phase B/C 产出的 index 不包含 `baselineVersion`、`shards`、`sinceVersion` 和
`schemaVersion`。这些在 Phase D（package/publish）阶段补充：

- `schemaVersion`：固定常量，在打包时注入
- `baselineVersion`：从 `images-prev/` 或 baseline Release tag 读取
- `shards`：baseline 分片文件名，在打包时注入
- `sinceVersion`：从 prev index 继承 + 新增条目设为 currentVersion

Phase D 的 `images-package` 步骤读取 Phase C 的 index，补充这些字段，
注入 `schemaVersion`，然后写入 delta zip。

## 5. baseline 分片实测（2026-08-06, 1362 项）

PNG → ZIP 压缩比 ≈ 0.996（PNG 已内建 DEFLATE，zip 二次压缩收益 < 0.5%）。

| 分片 | 原始大小 | zip 后 | GitHub 2 GB |
|---|---|---|---|
| chararts-original | 1.81 GB | ~1.80 GB | ✅ |
| chararts-large | 0.75 GB | ~0.75 GB | ✅ |
| chararts-preview | 0.07 GB | ~0.07 GB | ✅ |
| skinpack-original | 1.84 GB | ~1.83 GB | ✅ |
| skinpack-large | 0.63 GB | ~0.63 GB | ✅ |
| skinpack-preview | 0.06 GB | ~0.06 GB | ✅ |
| chararts 三档合计 | 2.63 GB | — | ❌ 超 2 GB |
| skinpack 三档合计 | 2.53 GB | — | ❌ 超 2 GB |

结论：必须按 **shard × variant = 6 片**分片，不能按 shard 合并三档。

客户端可以按需下载子集（例如只下 `*-large` + `*-preview`，跳过 `*-original`
以节省 ~3.6 GB 磁盘）。索引的 `shards` 字段列出全部 6 个分片，客户端自行决定
下载哪些。

## 6. Release tag 隔离（Phase D 约束）

图片 Release 和 JSON 数据 Release 共享同一个 GitHub 仓库，但**不能共享
`latest` 指针**。两种产品线必须按 tag 前缀显式发现：

- JSON 数据 Release：tag 前缀 `data-`，现有 `check.latest_published_version()`
  和 `publish.py` 已按此约定工作。
- 图片 Release：tag 前缀 `images-`（baseline 用 `images-baseline-<ver>`，
  delta 用 `images-<ver>`）。

Phase D 的图片发布逻辑**不得**使用无 tag 的 `gh release view` / GitHub
`/releases/latest` 端点查找上一份图片 Release，必须显式按 `images-*` 前缀
过滤。同理，JSON 管线的检测逻辑也不应受图片 Release 抢占 `latest` 影响。

现有 `check.latest_published_version()` 已通过 tag 正则
`(?:data|upstream|gamedata)-...` 限定前缀，不受 `images-*` tag 干扰。

## 7. v2 多分片契约（显式启用）

> **状态：已取消生产激活（2027-01-02，关联 prts-mcp ADR-0032）**
>
> 生产仓从未发布 `images2-*`（`akdp-images/v2`），不再按原计划在 2027 春节切换生产通道。现行生产维持 `akdp-images/v1`（`images-*`）并叠加 detached `.sig` 发布签名（关联 prts-mcp `ADR-0031`），平稳服务至 `2027-07-02` `lts/2.8` EOL；下一代多分组统一美术通道（`artwork-*`）将在后续独立设计与交付。本节内容仅保留为历史代码与实验契约参考。

`akdp-images/v1` 保持原有含义。产品化代码支持显式选择 `akdp-images/v2`，正常生产仍发布 v1；软件合入不会自动切换生产协议。v2 使用独立命名空间：`images2-baseline-<versionId>` 保存 baseline 分片与索引，`images2-<versionId>` 保存版本索引、delta 分片及可选的 `images-build-state.json`。图片发布不设置 GitHub Latest。

v2 保留全量 `artworks` 及其变体文件、尺寸、字节数与 SHA-256 字段，以以下字段取代 v1 的字符串 `shards` 映射：

| 字段 | 含义 |
| --- | --- |
| `schemaVersion` | 固定为 `akdp-images/v2`。 |
| `baselineVersion` / `currentVersion` | 当前 baseline 与该版本的数据身份。按数据版本排序，不按 Release 创建时间排序。 |
| `previousVersion` | baseline 索引为 `null`；后续版本为同 baseline 下直接前驱，满足 `baselineVersion <= previousVersion < currentVersion`。 |
| `baselineParts` | baseline 的不可变物理分片数组，同一 baseline 期间逐版本原样保留。 |
| `deltaParts` | 该版本新增或变更文件的物理分片数组；baseline 和空增量为 `[]`。 |

每个物理分片包含 `file`、`bytes`、`sha256`、`group` 与 `members`。`group` 为逻辑类别和变体组成的键，如 `chararts-large`。`members` 按 PNG 文件名映射到 `{bytes, sha256, group}`，成员组与分片组一致。资产名与成员名均为不含路径分隔符的文件名，长度与摘要描述实际 ZIP 和 PNG 字节。每组 `baselineParts` 或 `deltaParts` 内的物理分片名和成员名不能重复；delta 可以覆盖 baseline 中的同名成员。

打包按逻辑组和文件名确定性排序，目标 1 GiB，再以实际 ZIP 大小继续拆分。单个资产必须小于 2 GiB；打包预算为索引、构建状态及后续签名预留位置，超限在发布前失败。分片数量随输入增长，不使用固定槽位表。正常 v2 构建按上游版本的季度轮换 baseline，也可显式请求完整 re-baseline。

baseline 全部校验完成并公开后，才公开引用它的哨兵版本或后续版本。delta 的 baseline 与前驱须已公开且血缘匹配。重跑会核对远端资产；只修复 draft 的未完成上传，不覆盖已公开内容。只有成功发布后才推进生产者本地前驱索引与构建状态。

消费者按所需变体选择分片，并验证 ZIP、成员和最终目标文件；完整验收后原子切换代际。`artworks` 是当前版本的完整集合，删除以该集合为准，不依赖额外删除清单。构建状态是生产者的增量提取信息，不是消费者读取索引的前置条件。SHA-256 校验不等同于发布者认证，签名另行交付。

原计划将生产 v2 首次激活与 2027 春节候选 re-baseline 窗口结合，该切换计划已于 2027-01-02 正式取消（关联 prts-mcp `ADR-0032`）。生产仓继续维持 `akdp-images/v1`（`images-*`）并叠加 detached `.sig` 发布签名，不再激活 `images2-*` 生产通道；下一代多分组统一美术通道（`artwork-*`）将在后续独立设计与交付。
