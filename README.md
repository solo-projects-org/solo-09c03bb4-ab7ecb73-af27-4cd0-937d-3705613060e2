# 叠加图重建取图方案服务

巡天组场景:一张叠加图混入坏曝光,部分原片已离线。本服务在同一网格上登记
原片 / 叠加图及其所含原始曝光的整数权重,针对"旧图剔除坏曝光"的目标,从
当前**可读**的图中做有理数域上的**精确试算**,给出取图方案(图号 + 精确分数
系数,允许负系数即"减图"),并在方案签发前复核用图可读性。

两批巡天数据有时会给同一次原始曝光打上不同标签。服务提供**标签归并** API:
数据员指定保留标签与要并入的已登记标签,归并后查图 / 试算均按保留标签聚合
权重,旧标签持续可用;每次归属变化后,未签发方案自动退回重算,已签发方案
按试算时的标签与目标权重原样保留。

技术栈:FastAPI + SQLite(标准库 `sqlite3`)+ `fractions.Fraction` 精确求解。

## 核心思路

把每张图看作曝光空间中的一个整数列向量 `v`(第 i 个分量 = 该图含第 i 个曝光
的权重)。指定旧图与要剔除的坏曝光后:

- **目标向量 t**:旧图权重中坏曝光置 0;网格内其余曝光(额外曝光)目标为 0;
- **候选图**:本网格全部可读图(含旧图自身,若仍可读——`旧图 − 坏曝光原片`
  往往是最省的方案);
- **求解**:`V·c = t` 在 **Q** 上精确求解(Gauss-Jordan 消元,`Fraction`
  运算,无浮点误差),自由变量取 0。组合后坏曝光与额外曝光权重必为 0,
  其余曝光精确保留旧图权重;
- **无解** → `422 no_solution`(无法重建);
- **签发**:复核方案全部用图仍可读,任一已下线 → `409 stale_plan`
  (退回重算);无关图下线不影响签发。已签发的方案是历史事实,重复签发幂等
  返回,不再复核。

## 标签归并

同一网格内,一次原始曝光可能同时存在多个已登记标签(如两批数据分别记作
`E2` 与 `EXP-2`)。归并 API `POST /grids/{id}/label-merges` 由数据员指定
保留标签 `keep_label` 与待并入标签 `merge_labels`:

- **并集查找结构**:`exposures.canonical_id` 自引用,根曝光(保留标签)为
  `NULL`,被归并标签指向根。支持链式归并(如 D→C、C→A),归并后所有旧标签
  都解析到最终保留标签 A;
- **图权重不物理改写**:权重行始终挂在登记时的曝光行上,查图(`GET
  /images/{id}`、`GET /grids/{id}/images`)与试算时按保留标签把同一曝光的
  权重**相加**,**省略和为零的项**,图号(`image_id`)沿用不变;
- **旧标签仍可用**:归并后登记新图、指定剔除曝光时,旧标签与保留标签等价,
  均解析到同一曝光;同一次登记中多个别名的权重先求和,零和项不写入;
- **方案退回**:每次归属实际发生变化后,本网格所有 `computed` 方案置为
  `invalidated`;对其签发返回 `409 stale_plan`(`reason=label_merged`),
  须按归并后目录重新试算。已签发(`issued`)方案不受影响;
- **试算时快照**:方案保存试算时刻的坏曝光标签与目标权重
  (`plan_bad_exposures.label`、`plan_target_weights`),已签发方案永远按
  **试算时的标签和目标权重**查询;
- **失败保持原样**:任一标签未登记(404 `label_not_found`)或请求体非法
  (422)时整笔事务回滚,目录与方案均不变;已同属一个曝光的标签重复并入视为
  幂等空操作,不退回方案;
- **完整状态语义**:每个 HTTP 请求独占一个数据库事务,试算 / 签发 / 归并
  只会看到归并前或归并后的完整状态,不存在中间态。

## 快速启动(Docker Compose)

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ,SQLite 数据持久化在命名卷 app-data(/data/app.db)
```

本地开发(不需要 Docker):

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # 默认库文件 ./app.db,可用 DATABASE_PATH 覆盖
pytest                               # 运行测试
```

## 试跑

服务启动后执行端到端脚本(依赖 `curl`、`jq`,可用 `BASE` 覆盖地址):

```bash
./examples/requests.sh
```

脚本覆盖两段流程:

1. 基础流程:登记网格/曝光/图 → 试算剔除坏曝光 → 用图下线后签发被退回(409)→
   重新试算(自动改用减图)→ 无关图下线照常签发(200)→ 退回方案恢复 →
   无解示例(422);
2. 归并流程:归并 B→A(权重相加、零和省略、图号沿用)→ 旧标签登记新图 →
   未签发方案退回且签发被拒(409 `label_merged`)→ 已签发方案保留试算时
   标签快照 → 按归并后目录重新试算(坏曝光接受旧标签)→ 链式归并 D→C→A →
   归并失败回滚(404,目录不变)→ 幂等空操作。

手工 curl 示例:

```bash
# 建网格、登记曝光
curl -X POST localhost:8000/grids -H 'Content-Type: application/json' -d '{"name":"field-1"}'
curl -X POST localhost:8000/grids/1/exposures -H 'Content-Type: application/json' \
  -d '{"labels":["E1","E2","E3"]}'

# 登记原片与旧叠加图(weights 为 {曝光标签: 非零整数权重})
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"orig-e2","kind":"original","weights":{"E2":1}}'
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"stack-old","kind":"stack","weights":{"E1":1,"E2":1,"E3":1}}'

# 标签归并:把 E2、E3 并入保留标签 E1(旧标签不删除,仍可使用)
curl -X POST localhost:8000/grids/1/label-merges -H 'Content-Type: application/json' \
  -d '{"keep_label":"E1","merge_labels":["E2","E3"]}'

# 下线上线
curl -X PATCH localhost:8000/images/1 -H 'Content-Type: application/json' -d '{"readable":false}'

# 试算:旧图剔除坏曝光 E2(归并后 E2 与 E1 同曝光,等价于剔除 E1)
curl -X POST localhost:8000/grids/1/reconstructions -H 'Content-Type: application/json' \
  -d '{"old_image_id":2,"bad_exposures":["E2"]}'

# 签发方案
curl -X POST localhost:8000/plans/1/issue
```

响应中每个方案项给出 `image_id`、`numerator`/`denominator` 及字符串形式的
`coefficient`(如 `"3/2"`、`"-1"`),均为精确分数。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/grids` | 建网格(重名 409) |
| GET | `/grids/{id}` | 查网格 |
| POST | `/grids/{id}/exposures` | 批量登记曝光(幂等),响应含每个标签的保留标签归属 |
| GET | `/grids/{id}/exposures` | 列曝光(含 `canonical_label`、`is_canonical`) |
| POST | `/grids/{id}/label-merges` | 标签归并(未登记标签 404 整体回滚;返回归属映射与退回的方案号) |
| POST | `/grids/{id}/images` | 登记原片/叠加图及整数权重(支持旧标签,未知曝光 422,重名 409) |
| GET | `/grids/{id}/images` | 列图(权重按保留标签聚合,省略零和) |
| GET | `/images/{id}` | 查图(同上,图号不变) |
| PATCH | `/images/{id}` | 更新可读状态 `{readable: bool}` |
| POST | `/grids/{id}/reconstructions` | 试算取图方案(无解 422 `no_solution`) |
| GET | `/plans/{id}` | 查方案(坏标签/目标权重为试算时快照;状态含 `computed`/`issued`/`invalidated`) |
| POST | `/plans/{id}/issue` | 签发(用图下线 409 `reason=image_offline`;归并退回 409 `reason=label_merged`) |

## 数据迁移

服务启动时自动建表;对早期版本(无归并能力)的 SQLite 库执行就地、追加式
迁移:新增 `exposures.canonical_id`、方案快照表与 `invalidated` 状态
(重建 `plans` 表并保留全部历史行),迁移包在单事务内完成并做外键检查。
迁移前产生的旧方案没有目标权重快照,`target_weights` 为空数组,其余字段
正常;重新试算后即获得完整快照。

## 测试

```bash
pytest        # 38 个用例:求解器单测 + API 端到端 + 归并专项(聚合/零和/
              # 链式归并/旧标签/事务回滚/方案退回/已签发快照/迁移后行为)
```

## 设计取舍与已知限制

- 候选图包含旧图自身(若可读):允许"旧图 − 坏曝光原片"这类最省方案;
  旧图已离线时自动退化为用其他可读图重建。
- 多解时取自由变量为 0 的特解(确定性,按图号顺序选主元),不做"用图最少"
  等优化——可作为后续改进项。归并后若多张图变成相同列向量,同样按此规则
  只保留先登记的图。
- 图登记后原始权重行不可变(只有可读状态可更新);归并不改写权重,只改
  标签归属,保证已算方案不被悄悄改坏。
- SQLite 单写者,适合单实例部署;写事务设了 5s busy timeout 与 WAL 模式,
  多实例/高并发需换外部数据库。
- 未做认证鉴权;曝光标签、图名按网格隔离,跨网格互不可见。
- 归并以"标签同属一次曝光"为前提,服务不校验两批数据的物理一致性,由数据员
  负责正确性;归并不可通过 API 撤销(可重新登记标签后再归并)。
