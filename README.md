# 数据库主从复制 · 断电接管演练台（Flask + Docker Compose）

值班员在断电演练里用这个页面判断：**哪台副本能接替主库**。集群固定三副本
`db-1 / db-2 / db-3`，初始由 **db-1 担任主库**，另外两台为就绪从库。

核心流程：向「当前主库 + 一个就绪从库」提交一笔试写 → 主库先落盘 → 值班员单独
模拟所选从库的落盘回执 → 值班员确认写入。同一时刻最多一笔待确认试写。
模拟掉电保留各副本已落盘的记录；主库掉电立即停写，未确认的试写作废，
迟到回执不能确认它。停写后可选就绪副本接管，候选必须持有**全部已确认写入**，
缺任何一笔都列出缺失编号并继续停写。接管成功后由新主库接收试写。

- 后端：Python 3.11+/Flask 3，单进程内存状态，`threading.RLock` 保护所有状态变更。
- 前端：服务端渲染 + 原生表单，**禁用 JS 也能完整演练**；无外部 CDN / 无构建。
- 启动：Docker Compose（见下），也可直接 `python app.py`。

---

## 1. 用 Docker Compose 启动

```bash
cd <仓库目录>
docker compose up --build -d          # Compose v2；或 docker-compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f                # 内置 healthcheck：GET /healthz
docker compose down
```

仓库同时提供 `compose.yaml` 与等价的 `docker-compose.yml`，兼容 v1 / v2 命名。
容器固定 `gunicorn --workers 1 --threads 8`：演练状态在进程内存中，多 worker 会各持
一份状态，所以必须单 worker（多线程足以应对并发）。

不用 Docker：

```bash
python3 -m pip install -r requirements.txt
python3 app.py                        # http://127.0.0.1:8000
# 或： gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 app:app
```

---

## 2. 页面与操作

页面从上到下：

1. **顶部横幅**：当前主库、主库启动编号、主子纪元（每成功接管一次 +1）、已确认写入笔数、
   就绪从库数、写入是否开放 / 停写原因。
2. **① 试写**：输入内容 + 选择就绪从库 → 提交。出现待确认卡片后：
   - **模拟 `<从库>` 落盘回执**：产生回执（携带从库当前启动编号）；
   - **确认写入**：只有主库仍可用、从库仍在线且就绪、回执启动编号 == 从库当前编号，
     三者同时满足才确认；
   - **手动作废**：值班员主动放弃这笔待确认试写。
3. **③ 接管**：仅在主库停写后出现，逐个列出候选副本（在线/就绪/盘上记录笔数），
   点「由 `<副本>` 接管」。缺失已确认写入的候选按钮仍可点，但会被拒绝并显示缺失编号。
4. **② 副本与磁盘**：每台副本的供电、启动编号、就绪、盘上记录（绿色=已确认，
   灰色带删除线=未确认/已作废记录，仍留在磁盘上），以及「模拟掉电 / 恢复供电 / 标记就绪」。
5. **试写记录**：每笔试写的主库→从库、从库回执、状态（待确认/已确认/已作废）与作废原因。
6. **事件日志**：所有动作的时间线与说明。

### 一次完整演练（写到一半掉电 → 落后副本接管）

1. 初始：`db-1` 主库，`db-2`/`db-3` 就绪。
2. 提交试写「A」，选 `db-2`；**先不要点确认**。
3. 在 `db-1` 卡片点「模拟掉电」→ 主库立即停写，试写 #1 变「已作废（主库掉电）」。
4. 回待确认卡片已消失；对 #1 点「模拟回执」（试写记录行里），会被拒为 **迟到回执**，
   只显示在记录里，状态仍是已作废。`db-1` 盘上仍保留 #1。
5. 「③ 接管」出现：两个从库都没持有全部已确认写入（此刻已确认集合为空），
   任选一个即可接管；接管后新主库接收试写。

### 落后副本被拒（核心判定）

已确认写入是全局账本，候选副本的磁盘必须包含其中每一笔：

1. 试写 #1 选 `db-2`，回执 + 确认；试写 #2 选 `db-3`，回执 + 确认。
   → `db-2` 盘上只有 #1，`db-3` 盘上只有 #2（#2 是最后一笔）。
2. `db-1` 掉电 → 停写，已确认集合 `{#1, #2}` 保留。
3. 选 `db-3` 接管 → **拒绝**：`缺少已确认写入 #1`，页面徽标显示「缺少 #1」，
   `db-3` 虽持有最后一笔也不行；选 `db-2` → 拒绝：缺少 #2。集群保持停写。
4. 只有持有 `{#1, #2}` 的副本才能接管（见下方实测路径 C）。

---

## 3. 规则与实现

### 3.1 试写状态机（`replication_model.py: Drill`）

| 状态 | 含义 |
|---|---|
| `pending` 待确认 | 主库已落盘，等待从库回执 / 值班员确认 |
| `confirmed` 已确认 | 主库 + 所选从库均落盘且确认时校验通过，计入全局账本 |
| `void` 已作废 | 确认前主库掉电/不可用、所选从库不再就绪、回执启动编号失效，或值班员手动作废；**不可恢复为已确认** |

- 同一时刻至多一笔 `pending`（提交时若已有待确认，返回 `409/pending_exists`）。
- 提交时主库立即把记录写进自己的磁盘（`on_primary_disk` 恒为真）；从库只有模拟回执后
  才在磁盘上出现该记录。
- 确认写入的四个前置条件：试写仍待确认、主库仍为当前主库且未停写、从库在线且就绪、
  回执启动编号与从库当前启动编号一致。任一不满足 → 作废并返回对应错误码。
- 掉电**只**改变供电/就绪；任何副本的 `disk` 集合都不会被清空。

### 3.2 掉电 · 停写 · 迟到回执

- 主库掉电：`writes_stopped = True`，并立即把当时的待确认试写置为 `void`
  （原因 `primary_power_loss`）。手动作废 / 从库失效也会置 `void`。
- 停写是**粘性**的：原主库即使恢复供电、重新标记，也不会自动恢复写，必须由副本接管。
- 对已作废试写模拟回执 → 标记为「迟到回执」，记录实际落到的启动编号，只留痕，
  绝不改状态；对已作废试写调用确认 → `409/no_pending`。

### 3.3 接管判定

停写后，候选 `C` 必须同时满足：不是当前主库、在线、就绪；且
`confirmed_ids ⊆ C.disk`。缺失 = `confirmed_ids - C.disk`：

- 缺失非空 → 返回 `409/missing_writes`，消息里列出缺失编号（带 `#`），
  记录一次被拒的接管（含 `missing` 列表），主库与停写状态都不变。
- 缺失为空 → 接管成功：`primary = C`，`epoch += 1`，解除停写，
  原主库降为从库（其就绪标记不受影响，但不再接收试写）。

作废的试写即便留在某些副本磁盘上，**不**计入 `confirmed_ids`，不影响完整性判定。

### 3.4 HTTP 接口

```text
GET  /                                    页面
GET  /healthz                             健康检查
GET  /api/state                           完整状态
POST /api/reset                           复位
POST /api/writes                          {"value":"...","replica":"db-2"}
POST /api/writes/pending/receipt          模拟当前待确认试写的从库落盘回执
POST /api/writes/<seq>/receipt            对指定试写模拟回执（已作废 -> 迟到回执）
POST /api/writes/pending/confirm
POST /api/writes/pending/abort
POST /api/servers/<id>/power-off
POST /api/servers/<id>/power-on
POST /api/servers/<id>/ready
POST /api/failover                        {"candidate":"db-2"}
```

错误统一返回 `{"ok":false,"code":...,"message":...,"state":...}`，`http_code` 随错误码：
规则冲突 `409`，未知副本/非法输入 `400/404`。HTML 表单对应 `/ui/...` 路由，
flash 后 PRG 重定向回页面。

---

## 4. 交付前实测结果（本仓库内真实执行）

执行环境：Debian 12 / Python 3.11.2。**该沙箱没有 docker CLI/daemon**（见余项），
因此用与镜像相同的依赖（`Flask 3.1.3 / gunicorn 23.0.0`）和 Dockerfile 同款
`gunicorn --workers 1 --threads 8 app:app` 启动真实服务后测试。

### 4.1 单元 + HTTP 测试：30/30 通过

```text
$ python -m unittest discover -s tests
Ran 30 tests in 1.124s
OK
```

覆盖：主库先落盘、回执前不可确认、只有一笔待确认、掉电停写与试写作废、
迟到回执不能确认、从库掉电/重启（启动编号变化）导致回执失效、手动作废、
接管前必须停写、候选必须在线就绪、**缺一笔（即使持有最后一笔）拒绝接管并列出缺失编号**、
作废记录不阻塞接管、完整副本接管后新主库接收试写、复电不自动恢复写、
并发交错（8 线程 × 50 次随机操作，已确认集合只增不减、停写时无待确认）、
HTML 表单无 JS 全流程。

### 4.2 对 gunicorn 实跑服务的端到端脚本：45/45 通过

```text
$ python3 scripts/e2e_check.py http://127.0.0.1:8000
```

实测片段（全部通过）：

```text
路径 A：写到一半掉电
✅ A1 试写 #1 提交成功，状态待确认
✅ A2 主库落盘但从库尚未落盘
✅ A3 主库掉电后写入停止、待确认试写作废
✅ A5 主库掉电不清空已落盘记录
✅ A6 迟到回执被拒（409/late_receipt）
✅ A7 迟到回执只留痕，试写仍为已作废、未确认
✅ A8 迟到回执确实落到了 db-2 磁盘（记录保留）
✅ A9 已作废试写不能被确认（409）
✅ A10 主库掉电后不能提交新试写（409/writes_stopped）
✅ A11 原主库复电后仍然是停写状态

路径 B：落后副本接管
✅ B8  db-2 持有 #1、db-3 持有 #2（db-3 持有最后一笔）
✅ B10 已确认写入 #1、#2 在掉电后仍计入
✅ B11 db-3 虽有最后一笔 #2，但缺 #1 -> 拒绝接管（409/missing_writes）
✅ B12 拒绝信息列出缺失编号，且只列真正缺的那笔  missing=[1]
✅ B13 拒绝后主库不变（仍 db-1）、继续停写
✅ B14 db-2 缺最后一笔 #2 -> 同样被拒绝

路径 C：完整副本接管成功
✅ C4 db-2 接管成功
✅ C5 主子纪元递增到 E2
✅ C6 新主库 db-2 接收试写
✅ C7 新主库下的试写可确认（已确认 #1 #2 #3）

路径 D：从库回执后重启
✅ D7 重启后旧回执不能确认（409/stale_receipt）
```

### 4.3 网页表单路径（urlencoded + Cookie/flash）

用 `curl` 按页面表单契约复现并保存渲染 HTML 核对：

- `POST /ui/writes`（`value=UPDATE t SET x=1`、`replica=db-2`）302 → 回页面，
  含「待确认 #1」「「UPDATE t SET x=1」」「尚未模拟回执」「等待从库 db-2 的落盘回执」；
- `POST /ui/writes/pending/receipt` → 页面含「启动编号 #1 · 时间」「确认写入」；
- `POST /ui/servers/db-1/power-off` → 页面含「已停写」「主库掉电，试写作废」
  「由 db-2 接管」「由 db-3 接管」；
- 试写 #1→db-2、#2→db-3 都确认后掉电，`POST /ui/failover`（`candidate=db-3`）→
  页面含「拒绝 db-3 接管：缺少已确认写入 #1」与徽标「缺少 #1」；
- `POST /ui/failover`（`candidate=db-2`）→ 页面含「当前主库：<b>db-2」「接管成功」；
- 全部副本掉电时页面含「候选副本必须在线」，候选按钮 `disabled`；
  复电未就绪时显示「未就绪」「标记就绪」。
- `GET /static/style.css` 200；所有掉电/无效状态页面均 200 可渲染。

### 4.4 交付物校验

- `compose.yaml` 与 `docker-compose.yml` 内容一致，PyYAML 解析通过：
  服务名 `replication-drill`、`build.context=.`、端口 `8000:8000`、healthcheck 齐全。
- 依赖 `Flask==3.1.3`、`gunicorn==23.0.0` 在干净 `--target` 目录安装成功并实跑通过。
- Dockerfile 基础镜像 `python:3.12-slim`，单 worker 多线程。

---

## 5. 余项与已知限制（如实说明）

1. **未在本沙箱真正执行 `docker compose up --build`**：环境没有 docker CLI 与
   `/var/run/docker.sock`。已完成 Compose YAML 合法性、依赖全新安装、以及用 Dockerfile
   同款 gunicorn 命令实跑全部 45 项检查；首次在带 Docker 的机器上仍建议实际 `--build`
   一次确认基础镜像拉取。
2. **未做真实浏览器像素级截图**：环境无 Chromium/Playwright；已用真实 HTTP 服务 +
   服务端渲染 HTML 的关键串断言、表单 302/Cookie 流程验证页面行为，未做视觉回归。
3. **状态为进程内存态**：容器重启或 `docker compose restart` 回到初始健康基线；
   没有持久化卷与多副本部署，定位是内网单人/小班演练工具。跨重启保留需要外置状态。
4. **“模拟回执”是唯一产生从库落盘的方式**：没有真实数据库/网络，回执由页面按钮触发，
   用于教学演示；真正的复制延迟/半同步不在建模范围内。
5. **启动编号用于防旧回执**：掉电→复电才 +1；只改变就绪标记（未掉电）不改变编号。
   若希望把“从库掉电但未重启”也视为回执失效，模型已因“不再就绪”而作废该笔。
6. **候选补齐途径**：当前页面不允许直接把缺失记录复制给候选副本（防止演习绕过完整性）；
   实际生产中由运维从完备副本/备份补齐后再接管，本工具只负责如实拒绝并列出缺失编号。

---

## 6. 目录结构

```text
app.py                 # Flask 路由 / JSON API / 表单 PRG / 全局锁与状态
replication_model.py   # 试写状态机、掉电停写、迟到回执、接管完整性判定
templates/index.html   # 演练台页面（无 JS 也可完整操作）
static/style.css       # 样式
tests/test_drill.py    # 30 个 unittest（规则 + HTTP + 并发交错 + 表单）
scripts/e2e_check.py   # 对运行中服务的 45 项端到端复测（标准库）
Dockerfile             # python:3.12-slim + gunicorn 单 worker
compose.yaml           # Docker Compose v2
docker-compose.yml     # 等价的 v1 文件名
requirements.txt       # Flask==3.1.3, gunicorn==23.0.0
```
