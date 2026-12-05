# NFSv3 READDIRPLUS 分批扫描 · Flask 本地演练

备份程序分批扫描共享目录时，目录可能在两页之间被改名、旧名被新文件占用。
本项目用一个 Flask 网页 + JSON API，把 NFSv3 `READDIRPLUS` / `LOOKUP` / `READ`
的关键语义做成可复现的本地演练：

- 样例目录固定为 **`a`、`b`、`c`、`d`** 四个文件，网页按**文件名字典序**、
  **每页 2 条**列出文件名与不透明句柄（fileid = inode，fh 编码 dev+ino）；
- 分页严格使用**成对的 `cookie` 与 `cookieverf`** 续读（首页 cookie=0 + 零 verifier）；
- 网页可执行 `b → 0-b` 改名、在旧名 `b` 上新建不同正文的文件；
- 随后用旧游标续读，可观察到两种 NFS 语义分支：
  - **strict（严格代际，默认）**：cookieverf 绑定目录代际，目录一变，旧成对游标
    返回 **`NFS3ERR_BAD_COOKIE`（10003）**，客户端必须从 cookie=0 重扫，
    新顺序为 `[0-b, a, b, c, d]`（3 页）；
  - **snapshot（快照一致）**：首次扫描冻结整版目录，旧 cookie+verifier 继续取
    同一版原列表，第二页返回 `[c, d]` 并 EOF，完整扫描仍是 `[a, b, c, d]`；
- 无论哪种策略，凭首页捕获的 **b 旧句柄 READ** 都解析到改名后的 `0-b`，
  读到改名前的原始正文；新建的 `b` 是全新 inode / 全新句柄 / 新正文。
- **覆盖改名可靠性（本次修复）**：网页改名表单默认 `b → c` 并带**明确的「允许覆盖
  目标」选项**；`/api/ops/rename` 的覆盖路径是事务化的（硬链备份旧目标 inode →
  原子替换 → 目录代际 `meta.json` durable 提交 → 事务日志恢复）。代际写盘失败时
  接口报错并**自动回滚**：b/c 各自保留原名、句柄、正文，旧 strict 游标照常续读；
  成功覆盖后源句柄在 `c` 名下读源正文、原 c 句柄返回 `NFS3ERR_STALE`、旧游标返回
  `NFS3ERR_BAD_COOKIE`；进程中途退出且无回包时，用原数据卷重启只会收敛到
  「改名前」或「完整覆盖」。页面另有故障注入卡与
  [`scripts/test_overwrite_rename.py`](scripts/test_overwrite_rename.py) 专项自测
  （含写盘失败、两种崩溃相位、整服务重启后结果复核）。

> 这是**语义演练台**，不是真正的 NFS 服务器（不监听 2049、无 RPC/XDR）。
> 实现细节与边界见 [`docs/实现说明.md`](docs/实现说明.md)；
> 双策略端到端实测记录（含完整报文、列表、正文与断言）见
> [`docs/实测记录.md`](docs/实测记录.md)。

## 快速开始（Docker Compose，推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 样例目录与游标状态保存在命名卷 `nfs-readdirplus-drill-data`（容器内 `/data`），
  首次启动由 `docker/entrypoint.sh` 把镜像内 `seed/` 的 a/b/c/d 播种到 `/data/export`；
- 网页默认策略为 `strict`（可在页面顶部切换为 `snapshot`）；
- 页面右侧「🎬 规定场景一键演练」提供 **按当前策略执行** 与 **双策略对照** 两个按钮，
  自动跑完题目规定的全部步骤并输出核对时间线；
- 停止：`docker compose down`（加 `-v` 可同时清除数据卷、恢复全新样例）。

容器内跑无头实测脚本（仅标准库）：

```bash
docker compose exec web python scripts/run_scenario.py \
  --base-url http://127.0.0.1:8000 \
  --out /data/实测记录-in-container.md
```

宿主机跑（需要先 `docker compose up`，宿主机有 Python 3 即可，脚本零第三方依赖）：

```bash
python3 scripts/run_scenario.py
# 默认连接 http://127.0.0.1:8000，报告写到 docs/实测记录.md
```

脚本退出码 0 表示两轮全部断言通过；它会重置样例并依次执行：
首页 → 读 b 旧句柄/原文 → 改名 → 新建 b → 句柄对照 → 旧游标续读
（BAD_COOKIE+重扫 / 快照续完）→ 逐句柄读取最终全部正文。

覆盖改名（b→c）可靠性专项（41 项断言，含故障注入与崩溃重启收敛）：

```bash
# 容器内（服务已由 docker compose up 启动）
docker compose exec web python scripts/test_overwrite_rename.py \
  --base-url http://127.0.0.1:8000 \
  --out /data/覆盖改名修复实测.md \
  --snapshot-out /data/overwrite-success.json

# 宿主机（先 docker compose up，或 python wsgi.py）
python3 scripts/test_overwrite_rename.py   # 默认连 http://127.0.0.1:8000，报告写 docs/覆盖改名修复实测.md
```

专项自动覆盖：不勾覆盖的 409 闸门 → 武装「代际写盘失败」后改名报错且回滚
（b/c 原名/句柄/正文不变、旧 strict 游标续 `[c,d]`）→ 武装 `after_swap` /
`after_backup` 崩溃点后真实中断连接并等待服务重生，核对重启收敛为完整覆盖 / 改名前
→ 无故障成功覆盖的 STALE/BAD_COOKIE 语义。整容器重启后可复核客户端已收到的结果：

```bash
docker compose restart web
docker compose exec web python scripts/test_overwrite_rename.py \
  --check-persisted /data/overwrite-success.json
# 失败结果持久化则用 --failure-cycle 生成快照、重启后 --check-failure-persisted <快照>
```

> 沙箱/CI 中没有 Docker 时，可用与容器同形的
> `gunicorn -w 1 --threads 4 --worker-class gthread -b 127.0.0.1:8000 wsgi:app`
> （配合 `NFS_EXPORT_DIR/NFS_STATE_DIR` 指向同一持久目录）做等价验证；
> 本次交付的实测流水与重启复核结果见 [`docs/覆盖改名修复实测.md`](docs/覆盖改名修复实测.md)。

## 不用 Docker，本地直接运行

```bash
pip install -r requirements.txt          # 或 pip install flask gunicorn
python wsgi.py                            # 默认 127.0.0.1:8000
# 然后另开终端：
python3 scripts/run_scenario.py
```

可用环境变量覆盖路径与端口：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `NFS_EXPORT_DIR` | `<repo>/.runtime/export` | 演练用真实导出目录（a/b/c/d 所在） |
| `NFS_STATE_DIR` | `<repo>/.runtime/state` | `meta.json`（目录代际）、`events.jsonl` 与 `rename_tx/` 覆盖改名事务日志 |
| `NFS_SEED_DIR` | `<repo>/seed` | 重置/首启播种来源 |
| `NFS_SCAN_POLICY` | `strict` | 网页首次扫描默认策略 |
| `NFS_PAGE_SIZE` | `2` | 默认每页条数 |
| `NFS_ENABLE_FAULTS` | `1` | 是否开放 `/api/debug/faults` 故障注入（写盘失败/崩溃）；设 `0` 关闭 |
| `NFS_HOST` / `NFS_PORT` | `127.0.0.1` / `8000` | 监听地址（容器内由 compose 设为 `0.0.0.0:8000`） |

## 网页使用指引

1. 顶部选择游标策略（严格代际 / 快照一致），每页条数保持 **2**；
2. 点 **「▶ 开始 / 回到首页」**：表格出现 `a、b`，游标栏显示本次 `cookie=0`
   与返回的 16 位十六进制 `cookieverf`，下方可查看完整 RPC 请求/响应 JSON；
3. 点 **「下一页 →」**：用 `next_cookie=2` + 同一 verifier 续出 `c、d`，显示 EOF；
   「← 上一页」会用原成对游标重放该页；
4. 右侧改名表单默认 **`b → c`**：先**不勾**「明确允许覆盖目标」点执行，会看到
   409 / `NFS3ERR_EXIST` 反馈且两个文件不动；勾选该复选框后再执行即事务化覆盖，
   反馈框列出源句柄、被替换的原 c 句柄（随后 STALE）与新代际。也可把目标改成
   `0-b` 复现原 `b → 0-b` 流程；
5. 点「🎬 规定场景一键演练」的 **「🧪 执行覆盖改名专项核对」**，页内自动跑 10 项
   断言（409 闸门 / 覆盖成功 / 源句柄读源正文 / 原 c 句柄 STALE / 旧游标
   BAD_COOKIE / 列表 `[a,c,d]`）；上方两个原按钮仍跑 `b→0-b` + 新建 b 的双策略流程；
6. 「②b 覆盖事务 · 故障注入 · 重启恢复」卡可武装**代际写盘失败**（再点改名执行，
   观察 500 `rolled_back` 回滚反馈与旧游标续读）或选择崩溃相位武装后执行覆盖
   （页面显示连接中断并自动轮询等待服务恢复；Docker 的 `restart: unless-stopped`
   与 gunicorn worker 重生都会触发启动事务恢复）；
7. 回到扫描区点「开始」重扫，或直接点「下一页」用**旧游标**续读，观察
   BAD_COOKIE 红行 / 快照第二页；表格每行「读正文」或在③区粘贴句柄点 READ，
   验证句柄解析；④区实时显示当前目录项、冻结快照与事件流（含启动恢复事件）。

## 主要 HTTP API

| 方法/路径 | 对应 NFS 过程 | 说明 |
| --- | --- | --- |
| `POST /api/nfs/readdirplus` | READDIRPLUS(18) | 入参 `{cookie, cookieverf, page_size, policy, dir_fh}`；返回 `status/status_name/cookieverf/entries/eof/next_cookie`；NFS 级错误（如 10003）HTTP 仍为 200，体现在 `status` |
| `POST /api/nfs/lookup` | LOOKUP(3) | `{name}` → 当前名字的 `{fileid, fh, attributes}` |
| `POST /api/nfs/read` | READ(6) | `{fh, offset?, count?}` → `resolved_name/text_utf8/data_b64/size/eof` |
| `POST /api/ops/rename` | RENAME | `{src,dst,overwrite?}`；目标已存在且未显式 overwrite → 409/17（带 `overwrite_required`）；覆盖走事务（硬链备份+提交+恢复日志），成功返回 `handle_unchanged`/`replaced_target`，代际写盘失败返回 500 且 `rolled_back:true` 并已回滚 |
| `POST /api/ops/create` | CREATE（O_EXCL） | `{name,content}`，重名返回 409 / NFS3ERR_EXIST |
| `POST /api/ops/write` | WRITE | 覆盖已存在文件（同 inode，不动目录代际） |
| `GET/POST /api/debug/faults` | 演练故障注入 | `{meta_write_fail_once:true}` / `{crash:"after_backup|after_swap|after_commit"}` / `{clear:true}`；`NFS_ENABLE_FAULTS=0` 时 404 |
| `POST /api/reset` | — | 清空导出目录并重新播种 a/b/c/d，清空快照，代际单调递增 |
| `GET /api/state` | — | 当前目录项、代际、verifier、快照列表、事件流（含事务恢复事件） |
| `GET /api/config` / `/api/health` | — | 场景常量、配置与健康检查 |

## 仓库结构

```
.
├── app/
│   ├── __init__.py        # Flask 工厂 + 环境变量配置
│   ├── nfs_sim.py         # 核心引擎：cookie/verifier/代际/快照/句柄/inode 解析
│   ├── server.py          # HTTP 路由（NFS 过程 JSON 信封 + 变更操作）
│   ├── templates/index.html
│   └── static/app.js, style.css
├── seed/                  # a b c d 四个样例文件（重置/容器首启播种源）
├── scripts/run_scenario.py# 零依赖无头双策略实测 + 生成 docs/实测记录.md
├── scripts/test_overwrite_rename.py # 覆盖改名事务专项：41 项断言/故障注入/崩溃重启/持久化复核
├── docker/entrypoint.sh   # 容器播种 + 启动 gunicorn
├── Dockerfile             # python:3.12-slim + gunicorn 单 worker/gthread
├── docker-compose.yml     # 端口 8000 + 命名卷 /data + 健康检查
├── requirements.txt
├── docs/实现说明.md        # 实现、语义映射、覆盖事务修复、核对结果、待补项
├── docs/实测记录.md        # 由 scripts/run_scenario.py 生成的双策略实测记录
└── docs/覆盖改名修复实测.md # 由 test_overwrite_rename.py + 重启/jsdom 复核整理的专项实测记录
```
