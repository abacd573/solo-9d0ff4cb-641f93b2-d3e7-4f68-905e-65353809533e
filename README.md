# 运单箱号迁移服务

把旧库里"逗号分隔字符串"形式的运单箱号，迁移成 SQLite 明细表，并通过 FastAPI 同时对外提供：

- **旧端**：整单读取 / 凭修订号整单换箱（乐观锁，过期提交退回并保留当前箱号）
- **扫描端**：逐箱增删
- **回填管理端**：分批把旧库运单物化为明细行，支持暂停、重启续跑、与在线改箱交错

## 目录

```
app/                  FastAPI 应用
  config.py           环境变量配置
  database.py         SQLite 连接、建表、旧库只读 ATTACH
  models.py           Pydantic 报文模型
  services.py         运单读视图、整单换箱、逐箱增删、物化
  backfill.py         分批回填与后台回填线程
  main.py             路由与应用工厂
scripts/
  seed_legacy.py      生成旧库样例（已存在则不动）
  entrypoint.sh       容器入口：先播种旧库再启动服务
  smoke_test.py       端到端自测脚本（回填×改箱交错、过期提交、重启续跑）
tests/                pytest 用例
data/                 SQLite 数据目录（compose 挂载卷）
Dockerfile / docker-compose.yml
```

## 一键启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

首次启动会在 `./data/legacy.db` 播种旧库样例（10 张运单，含空箱串、重复箱号等边界数据），
新库 `./data/boxes.db` 自动建表。停止后再启动，回填进度从 `backfill_state` 表恢复
（残留 `processing` 回收为 `pending`）。**进度表只存未迁单**：运单迁成明细并提交后
其进度行立即删除，完成量由明细表 `waybills` 统计。

## 本地直接运行（无 Docker 时）

```bash
export PYTHONPATH=.pydeps
python3 scripts/seed_legacy.py
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 演示流程（/docs 或 curl）

1. 先看旧端读到的旧库数据（此时以旧字符串为准，`backfilled=false`）：
   `GET /api/legacy/waybills/WB0001`
2. 跑一批回填：`POST /api/admin/backfill/run?batch_size=3`，查看进度 `GET /api/admin/backfill/status`
3. 对**还没回填**的运单先在扫描端删一个箱（触发即时物化），再继续回填，确认被删箱号不会被写回
4. 旧端整单换箱：先 `GET` 拿 `revision`，`PUT` 时带上 `expected_revision`；
   期间若扫描端改过箱子，修订号变大，旧提交收到 `409` 且当前箱号原样保留，重新读最新修订号再提交即可
5. `POST /api/admin/backfill/start` 可让后台线程自动跑完剩余批次，`stop` 停止

## 自测

```bash
PYTHONPATH=.pydeps python3 -m pytest tests/ -v
PYTHONPATH=.pydeps python3 scripts/smoke_test.py
```

## 设计与一致性说明

- **物化是唯一的迁移动作**：回填批次和在线接口走同一个 `materialize_locked()`。新库已有该运单时，
  回填只把该单移出进度表、绝不重写明细，因此"回填把已移除箱号写回来"不可能发生。
- **进度表只跟踪未迁单**：`backfill_state` 只保留 `pending / processing / failed` 三态。
  运单明细在同一事务里提交时，进度行随 `DELETE` 一并生效；明细事务回滚时删除也回滚，该单仍是未完成。
  扫描端先物化的单提交后立即算完成，不必等任何回填批次。
- **完成与未完成同口径**：进度接口字段不变（`pending/processing/done/failed/total_known/...`），
  其中 `done` 取明细表 `waybills` 的已提交行数，其余取进度表，所有计数在同一只读快照里读取，
  不会出现"明细已提交但进度还没更新"的撕裂读数；`total_known = 已迁 + 未迁`。
- **已迁单绝不回流进度表**：旧库补登待办（`seed_pending`）只登记"进度表没有且明细也没有"的单；
  先前认领的回填若晚报失败，`_mark_failed` 先查明细，明细已存在则清掉残留行而不是写 `failed`；
  `retry-failed` 同样排除已有明细的单。
- **存量升级**：启动时若检测到旧版四态进度表（CHECK 含 `done`），在单个立即事务内先删除
  已有明细单的进度行，再把表重建为三态表（未迁的 pending/failed 保留、processing 回收为 pending），
  明细数据原样不动；升级可重复执行，新结构下每次启动也会自愈清掉"有明细却残留进度行"的不一致。
- **同一修订、同一组箱号**：两端共用同一个读视图，物化前读旧库字符串拆分结果，物化后读明细表；
  任何成功写操作（整单换箱 / 增箱 / 删箱）都让 `revision + 1`；幂等增删不推进修订号。
- **过期提交**：旧端 `PUT` 在事务内比对修订号，不一致直接回滚并返回 `409 + 当前修订号 + 当前箱号`；
  若该运单尚未物化，连物化动作和进度行删除也随事务一起回滚，不留副作用。
- **重启续跑**：回填状态落盘；启动时把残留 `processing` 回收为 `pending`，物化本身幂等可重试。
- **存储**：WAL 模式、写操作串行化（进程内写锁 + `BEGIN IMMEDIATE`），旧库以只读 URI 方式 ATTACH，
  对旧库的 INSERT/UPDATE/DELETE/DDL 实测均被 SQLite 拒绝。

## 实测记录（本次改动交付前）

- `pytest tests/`：21/21 通过。覆盖迁移前读视图、分批回填、交错改箱、过期提交、幂等、重启恢复，
  以及新口径专项：存量四态表升级（已迁单清出/未迁单续跑/新表拒绝 done）、旧库补登不回流、
  晚报失败不回流、扫描即完成且计数同快照、物化回滚后仍是未完成。
- `scripts/smoke_test.py`：25/25 通过，端到端覆盖 A 回填 / B 回填×改箱交错 / C 过期提交 /
  D 重启续跑 / E 后台线程并发 / F 进度表只存未迁单（回滚、即完成、晚报失败、补登、存量升级）。
- 真实 uvicorn 进程走 HTTP 验证（等价容器内启动）：
  - 预置旧版四态 `backfill_state`（含 done/processing/failed）+ 部分明细后启动，
    实测表自动重建为三态：WB0001/WB0002 的进度行清出且明细箱号原样保留，
    WB0003 等未迁单保留、processing 回收为 pending，进度接口 `done=2` 来自明细表；
  - 扫描端删箱即时物化后，进度接口立即 `done+1 / pending-1`、该单进度行消失；
  - `/docs` 返回 200，`/openapi.json` 14 条路径；分批回填、retry-failed、空跑 finished 均符合预期；
  - 旧库新增 WB0011 并预置 processing 后重启：自动回收为 pending；对其发过期提交得 409，
    明细 0 行、进度仍 pending（回滚未完成），随后一批回填迁完，最终进度表 0 行、明细 11 张。
- 扫描写入 × 回填交错压力：4 扫描线程 + 2 回填线程共 600+ 次写，0 错误、0 死锁、
  无重复箱号；终态进度表 0 行、明细 20 张，接口计数与库内行数完全一致。

## 已知余项

- 写锁是**单进程内**串行化；若未来要多副本部署，需改用单写节点或引入外部锁/队列（当前 compose 单实例足够）。
- 回填状态只跟踪旧库运单；旧库在服务运行期间新增运单时，下次调用任意回填接口会自动补登 pending
  （`seed_pending` 每次先跑，且只登记没有明细的单，已迁单不会回流）。
- 未接入认证鉴权，管理端接口默认仅在内网演示使用，上生产需补网关/鉴权。
- 本环境无 docker 二进制，compose 配置已按标准 v3 语法编写并做 YAML 校验，未在本机实际
  `docker compose up`；已用与 `scripts/entrypoint.sh` 等价的真实 uvicorn 进程走 HTTP 实测通过，
  容器内仅多一步 `seed_legacy.py` 播种（脚本本身幂等，已单独验证）。

