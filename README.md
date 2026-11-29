# 磅单日档核验服务(weighbridge-api)

清运费按时段核对**车次**与**净重**。磅房按 UTC 日整批提交磅单并发布日档,
稽核员留存**发布回执**;承运方凭版号就日内时窗**出证**(车次、净重合计 +
凭证),稽核员只用**留存回执 + 待核时窗 + 凭证**即可**复核**该版该时窗的
两项合计,空窗也能验。

## 快速启动

### Docker Compose(推荐)

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000 ,SQLite 数据在命名卷 weighbridge-data
```

### 本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

### 自测

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q        # 35 个用例
python3 scripts/demo.py           # 需服务已启动:发布->出证->复核->离线复核
bash examples/correction_demo.sh  # 需服务已启动:连续更正 v1->v2->v3 + 旧版出证
```

## 承诺方案(为什么凭证是对数级)

一个 UTC 日 = 1440 个分钟桶(每桶:车次数、净重合计)。对每个分钟边界
k(0..1440)定义前缀聚合 `P[k] = ([0,k) 的累计车次, 累计净重)`,共 1441
个边界值,放入 2048 叶 Merkle 树(其余为确定性填充叶)。

- **发布回执校验摘要**:`digest = SHA256(域 ‖ 磅房 ‖ 日期 ‖ 版号 ‖ 树根)`,
  绑定全天分时数据与该版号。
- **时窗 [s,e) 凭证**:`P[s]`、`P[e]` 两个边界值 + 各自的 Merkle 认证路径
  (各 `log2(2048)=11` 个哈希)。**时窗合计 = P[e] − P[s]**。
- 凭证只带汇总与校验材料,材料规模 O(log 1440),与时窗宽度无关;
  空窗(`P[e]==P[s]`,合计为零)同样可出证、可复核。
- 复核为纯函数:重算两条路径得树根,与留存回执摘要比对,再核对两项
  合计之差。伪造需破解 SHA-256 原像/碰撞。

## 连续更正的增量建树与进程缓存

磅房对同一 UTC 日的连续更正往往只动几张磅单,旧实现每次发布都整棵重建
2048 叶 Merkle 树。现引入**进程内单条树缓存 + 增量建树**:

- **缓存对象**:每个进程至多保留一条记录,即最近一次**提交成功**的
  `(磅房, UTC 日)` 凭证树(分钟桶、1441 个前缀边界、完整各层、版号)。
  同一键再次提交成功即整体替换;不同磅房/日之间后提交者整体替换
  先提交者,始终至多一条。
- **更正开始**:缓存命中同一 `(磅房, UTC 日)` 时,逐边界比较新旧前缀
  `(累计车次, 累计净重)` 二元组,**只重算累计值变化的分钟边界叶子**,
  再自这些叶子向上只重算**受影响的父节点**直到树根;未变化子树原样复用。
  缓存未命中(进程重启、被其他磅房/日替换、该日首次发布)则按原法整棵
  重建。
- **日末抵消仍计入**:净重增减或车次挪动即使在日末相互抵消,只要中途
  某边界的累计值发生过变化,该边界叶子与受影响上层节点一律重算
  (由逐边界比较天然覆盖);若两版分时汇总**完全相同**,则不重算任何
  哈希、树根不变,但版号递增、**照常发布新版回执**(摘要因版号而不同)。
- **旧树可并发出证**:增量建树在旧树的整体副本上进行,缓存项不可变;
  新版构建期间,上一版树仍可安全用于出证。
- **提交顺序与失败语义**:缓存只在数据库事务**提交成功后**、仍持有写锁
  时通过提交回调更新,因此严格按实际提交顺序串行替换;入库失败的批次
  整体回滚、回调不执行,**缓存不被改变**。
- **出证复用**:所查版本与缓存版一致时直接复用缓存的前缀与各层;未命中
  (查旧版、进程重启、缓存被替换)则按原法由入库分钟桶完整重建,且读路径
  **不回填**缓存。缓存为纯内存态,进程重启即空,不影响任何持久化数据。
- 该优化只改变服务端哈希计算路径,**整批上报、回执、出证响应、离线复核
  的报文格式与字段完全不变**,旧回执与凭证继续有效。

### 实测增量收益(本机基准,各 200 次均值)

| 更正情形 | 重算边界叶子 | 重算内部节点 | 整棵重建 | 增量建树 |
|---|---:|---:|---:|---:|
| 仅改日末附近 1 个桶 | 40 | 53 | 4.56 ms | 0.28 ms |
| 汇总完全相同(重发) | 0 | 0 | 4.68 ms | 0.10 ms |
| 挪动 2 桶、日末抵消 | 1340 | 1350 | 4.73 ms | 3.63 ms |
| 改早晨 1 个桶 | 1380 | 1391 | 4.72 ms | 4.89 ms |
| 大范围更正 | 1381 | 1391 | 4.67 ms | 4.55 ms |

局部/日末更正与相同汇总重发收益最大(约 16×–47×);由于前缀聚合的特性,
改动越早,受影响的累计边界越多,早晨的单点改动会波及其后大部分边界,
此时增量建树与整建成本接近(不会更慢一个数量级)。所有情形下增量树根都
与独立整棵重建逐字节一致(由 `tests/test_incremental.py` 随机化守护)。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/weighhouses/{wh}/days/{day}/batches` | 整批提交并发布新版 → 回执 |
| GET | `/api/weighhouses/{wh}/days/{day}/receipts` | 全部版本回执;`?version=N` 指定 |
| GET | `/api/weighhouses/{wh}/days/{day}/window` | 时窗出证:`?start=HH:MM&end=HH:MM[&version=N]` |
| POST | `/api/verify` | 复核(无状态,只用回执+时窗+凭证) |
| GET | `/health` | 健康检查 |

约定:

- `day` 为 UTC 日期 `YYYY-MM-DD`;磅单 `weighed_at` 必须带时区且落在该
  UTC 日内;`net_kg` 为非负整数公斤;`ticket_no` 批内唯一(409 冲突)。
- 时窗起止按分钟对齐(`HH:MM`,`end` 可为 `24:00`),**左闭右开**。
- 整日更正 = 同一 `(磅房, 日期)` 再提交一批,版号 +1;旧版仍可出证复核。
- 发布校验失败(重单号 409 / 越日 400 / 参数 422)整体回滚,原版照常供数。

## 请求示例

### 1. 发布(磅房整批提交)

```bash
curl -s -X POST http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-28/batches \
  -H 'Content-Type: application/json' -d @examples/publish_day1.json
```

响应(稽核员留存此回执):

```json
{
  "weighhouse": "weighhouse-01",
  "day": "2026-11-28",
  "version": 1,
  "digest": "1f44e23e9ff6bdc925fffa7d3a6b2a3a98c5bd5b903d6bc916488137bc6b0e60",
  "tree_root": "416b34e0b628839acfab710d85756fdab2bb46ffc5ab3ea4a890adfb6203dbb3",
  "slip_count": 6,
  "net_kg_total": 63795,
  "published_at": "2026-11-28T09:04:04+00:00"
}
```

### 2. 出证(承运方取时窗合计与凭证)

```bash
curl -s "http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-28/window?start=08:00&end=09:30"
```

响应(节选;`proof` 即凭证,含两个边界值与两条各 11 个哈希的路径):

```json
{
  "weighhouse": "weighhouse-01", "day": "2026-11-28", "version": 1,
  "digest": "1f44e23e…bc6b0e60",
  "window": {"start": "08:00", "end": "09:30", "start_minute": 480, "end_minute": 570},
  "trip_count": 2, "net_kg": 25100,
  "proof": {
    "start": {"k": 480, "trips": 1, "net_kg": 12480, "path": ["…11 个哈希…"]},
    "end":   {"k": 570, "trips": 3, "net_kg": 37580, "path": ["…11 个哈希…"]}
  }
}
```

### 3. 复核(稽核员,在线无状态端点)

```bash
curl -s -X POST http://127.0.0.1:8000/api/verify \
  -H 'Content-Type: application/json' -d '{
    "receipt": {"weighhouse": "weighhouse-01", "day": "2026-11-28",
                "version": 1,
                "digest": "1f44e23e9ff6bdc925fffa7d3a6b2a3a98c5bd5b903d6bc916488137bc6b0e60"},
    "window": {"start": "08:00", "end": "09:30"},
    "trip_count": 2, "net_kg": 25100,
    "proof": { /* 上一步响应中的 proof 对象 */ }
  }'
# => {"valid": true, "checks": {…全部 true…}, "error": null,
#     "computed": {"trip_count": 2, "net_kg": 25100}}
```

### 4. 复核(稽核员,离线 CLI,无需服务端在线)

```bash
python3 scripts/verify_proof.py --receipt receipt.json --proof window.json
# 输出逐项检查后打印 VALID / INVALID,退出码 0/1
```

`receipt.json` 为留存回执,`window.json` 为出证接口的完整响应。
`scripts/demo.py` 演示完整流程并把这两个文件写到 `examples/out/`。

### 5. 连续更正与旧版出证(增量建树)

载荷与脚本在 `examples/` 下:`correction_v1.json`(首发)、
`correction_v2.json`(只改一张磅单净重并补录一张)、
`correction_v3.json`(把一张磅单从 23:59 挪到 12:00,日末总量抵消但中途
累计值变化),以及一键脚本 `correction_demo.sh`(仅需 curl + 标准库
python3;自动取唯一 UTC 日,保证从 v1 开始):

```bash
bash examples/correction_demo.sh
# 可用 WF_DEMO_DAY=YYYY-MM-DD 固定日期,或传第一个参数指定服务地址
```

等价的手工 curl 流程(以 `2026-11-29` 为例):

```bash
# v1 -> v2 -> v3 三次整批发布(同一 (磅房, 日),版号自动 +1)
curl -s -X POST http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29/batches \
  -H 'Content-Type: application/json' -d @examples/correction_v1.json
curl -s -X POST http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29/batches \
  -H 'Content-Type: application/json' -d @examples/correction_v2.json
curl -s -X POST http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29/batches \
  -H 'Content-Type: application/json' -d @examples/correction_v3.json
# v3 与 v2 的 net_kg_total 相同(日末抵消),但 tree_root 不同(中途累计值变化)

# 旧版 v1 出证:缓存只留最新版,旧版未命中即按原法重建,响应格式不变
curl -s "http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29/window?start=08:00&end=11:00&version=1"
# 最新版 v3 出证:命中进程缓存
curl -s "http://127.0.0.1:8000/api/weighhouses/weighhouse-01/days/2026-11-29/window?start=08:00&end=11:00"
# 任一版凭证都可用留存的对应版回执走 POST /api/verify 或离线 CLI 复核
```

脚本实测输出要点:三版回执版号 `[1,2,3]`;v2、v3 的 `net_kg_total` 相同
而 `tree_root` 不同;v1 旧版窗口出证 3 车次 / 31510 kg、最新版 4 车次 /
37920 kg;三版在线复核与 v1 离线 CLI 复核均 `VALID`。

## 实测结果(本仓库交付前自测)

- `pytest`: **35/35 通过**,分三个文件:
  - `tests/test_api.py`(18):发布/回执、时窗合计与暴力统计交叉验证、空窗、
    零长窗、整日清零、版本更正与旧版复核、失败发布回滚、五类篡改拒验、
    参数校验、随机化 300 单 × 30 窗、离线 CLI 正反对照;
  - `tests/test_incremental.py`(8):增量树与整棵重建逐层字节一致(60 组
    随机)、旧树不可变、相同汇总零重算、日末抵消仍重算中途边界、局部改动
    对数级父节点、单边界上溯到根、入参校验、哈希确定性;
  - `tests/test_cache_api.py`(9):首次整建/更正走增量(叶子哈希计数)、
    6 次随机更正树根与独立整建一致、日末抵消改根、相同汇总发新回执且零
    哈希、单条缓存替换/驱逐、校验失败与注入存储失败均不污染缓存、出证
    命中与未命中结果逐字节一致、缓存项不可变、8 线程真实 uvicorn 并发
    连续更正后版号 1..9 连续且缓存版与库中最新版一致、九版旧凭证全复核
    通过。
- uvicorn 实跑 + curl:
  - `scripts/demo.py`:发布 v1 → 出证 `[08:00,09:30)` 得 2 车次 / 25100 kg
    → 在线复核 `valid:true` → 离线 CLI `VALID`(digest 与历史值逐字符一致,
    报文格式无回归);
  - `examples/correction_demo.sh`:连续更正 v1→v2→v3,v2/v3 日末总量相同
    而树根不同;旧版 v1 出证(3 车次 / 31510 kg)与最新版 v3(4 车次 /
    37920 kg)均在线复核通过,v1 凭证离线 CLI `VALID`;
  - 重单号(409)与越日(400)发布后版本与缓存均不变。
- 增量基准见上表:局部/日末更正与相同汇总重发约 16×–47× 加速,且增量树根
  与整棵重建一致。
- 凭证规模实测:每条认证路径 11 个哈希(2048 叶),凭证总计 22 个哈希 +
  2 个边界值,与时窗宽度无关。

## 已知限制 / 未完成项

- 进程缓存为**单机、单条、内存态**:多进程/多副本部署时各进程缓存独立,
  未命中即按原法重建,正确性不受影响但命中率取决于更正是否落在同一进程;
  缓存不持久化,进程重启后首发布/首出证为整建。
- 前缀聚合决定了增量收益的边界:改动发生得越早,受影响的累计边界越多,
  早晨的单点改动与整建成本接近;若未来更正集中在凌晨,可考虑改用分段
  前缀(分层聚合)进一步压缩重算范围,本次未做。
- 端点未加鉴权与签名:回执摘要本身自证(稽核员已留存),但回执的**交付
  渠道**真实性需另行保障(可后续加服务端签名/第三方时间戳)。
- 单机 SQLite(WAL),未做主备/高可用;并发写靠单写者事务串行化。
- 时窗粒度为分钟、范围为单个 UTC 日;跨日汇总需逐日出证后自行相加。
- 凭证只证明时窗**两项合计**,不含逐车明细(设计使然);如需单车次存在性
  证明,可在同一棵树上扩展叶子级路径。
- 本沙箱无 Docker 守护进程,`docker compose` 仅做静态配置核对(YAML 结构
  与字段可解析、构建路径存在),镜像构建与容器内运行未实测;本地 uvicorn
  全流程已实测通过。
