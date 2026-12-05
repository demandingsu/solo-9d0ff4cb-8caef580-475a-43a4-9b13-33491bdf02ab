# 影展接片 · 剪口闪动复看服务

短片放映前，接片员需要找出**剪口处需要复看的闪动**。本服务用 FastAPI 接收同帧率素材的
逐帧亮度和剪辑单，按片方设定的 **N、D、K** 扫描成片时间线，把超阈且涉及剪口的窗口整理成
复看清单；复看结论记入 SQLite，改剪后按窗口内容身份自动沿用或退回。

## 做成的功能

### 1. 素材上传、取帧校验与定长亮度块
- `POST /materials`：登记素材逐帧亮度（数组下标即源帧号，0 起），同帧率假设；上传格式不变，
  **可覆盖更新**。每次提交都落成一条新的**不可变上传**（`material_uploads`，含帧数），亮度按
  **定长块**（`material_blocks`，每块 256 帧）存库，素材行只指向最新已提交上传。
- `POST /edit-lists`：收下一份剪辑单，自动分配**递增版本号**且不可变；每个片段有独立
  `segment_no`，同一素材可被不同片段**重复取用**；引用不存在素材或源帧越界、片段编号重复
  都会在收单时以 422 拒绝。收单**只读各素材当前上传的帧数**来核对取帧范围，不读亮度。
- **计算时**（`POST /review-lists`）：计算开始前一次性把每个素材**钉到同一次已提交上传**，
  取帧范围按该上传的帧数复核；亮度只从与选段相交的定长块读取，从不整卷加载。长卷只取
  一小段时也只读覆盖该段的那几块。
- **同一次计算的帧数与亮度同源**：每卷的帧数、亮度都来自同一个钉住的 upload id；即使读到
  一半有人覆盖同名素材，也不会混入新数据。覆盖**之后**再发起计算，则解析到新的已提交上传，
  读到新数据。取帧越界会在写入清单前中止并回滚，原清单与复看台账保持不变。
- **旧库兼容**：启动时对旧版 `materials.brightness_json` 里的整卷亮度做一次性回填（拆成
  upload + 定长块），旧素材继续可算；旧库表结构仅补一个可空列，原有数据不动。

### 2. N/D/K 闪动检测（`POST /review-lists`）
- 以 N 帧为窗口（默认逐帧滑动，可用 `stride` 改滑步），统计窗口内相邻帧亮度**绝对差达到 D**
  （`abs(diff) >= D`）的帧对数。
- 只列出同时满足两条的窗口：
  1. 跳变次数**超过 K**（`count > K`）；
  2. 至少一次跳变**落在剪口**（相邻帧分属不同片段）。
- 每次跳变都标注：是否剪口、剪口编号（左片段号）、左右两侧的素材与**源帧号**、时间线帧号、
  两侧亮度与差值。
- 片内跳变再多、只要没有剪口跳变的窗口不会入选。

### 3. 复看记录与改剪沿用 / 退回（SQLite）
- 窗口身份 `window_key` = 窗口内每帧的 `(片段编号, 素材, 源帧, 段内偏移)` 序列哈希，
  **不含时间线位置**。
- 改剪后片段编号与源帧顺序照旧的窗口，即使整体**移位**也沿用原复看记录
  （已提交的窗口在新清单里标 `inherited=true`，状态仍为 `submitted`）。
- 换过片段或源帧的窗口身份改变，须重看（新窗口 `pending`）；内容已消失的旧窗口，其**旧页
  提交自动退回**为 `returned`，且退回页禁止再次提交（409）。
- `POST /reviews` 提交复看结论；`GET /reviews` 看台账；`GET /reviews/by-key/{key}` 按内容
  身份查单条记录。

### 4. 两种改剪顺序与历史可查
- **先收改剪再算**：先 `POST /edit-lists` 落新版本，再计算。
- **算完再确认改剪**：可先对旧单计算，之后再收改剪单重算；计算时不传 `edit_list_id` 即取
  最新剪辑单。
- 每次计算都生成一条**不可变清单**，响应与列表里都带 `edit_list_id` / `edit_list_version`
  标明所据剪辑单；重算期间及之后，`GET /review-lists/{id}` 仍可查上一份清单。

## 运行

### Docker Compose（推荐）
```bash
docker compose up --build
# API:      http://localhost:8000
# 交互演示:  http://localhost:8000/docs   （Swagger UI，可直接 Try it out）
# 健康检查:  http://localhost:8000/health
```
SQLite 数据文件放在命名卷 `fest-data`（容器内 `/data/fest.db`）。

### 本地直接运行
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FEST_DB_PATH=data/fest.db uvicorn app.main:app --reload
```

### 测试
```bash
pip install pytest httpx
python -m pytest tests/ -q
```

## 实测结论（摘要）

自动化测试 `tests/`（13 个用例全部通过）与真实 uvicorn HTTP 演练验证：

1. **基础闪动与改剪沿用**（`tests/test_api.py`）：跨剪口超限窗口入选、剪口两侧源帧标注正确；
   前置整段移位后 `window_key` 不变、`inherited=true`、状态保持 `submitted`；换源帧后旧窗口
   退回 `returned`、再交返回 409；历史清单均可回看。
2. **长卷短取**（`test_long_reel_short_read_touches_only_needed_blocks`，HTTP 演练同场景）：
   3000 帧素材只取 `2490..2520` 这一段时，SQL 层只出现与选段相交的块查询（长卷块 9、短卷
   块 0），全程没有 `brightness_json` 整卷选择；51 帧时间线只围绕剪口出入选窗口。同一素材被
   两个片段重复取用时，块缓存命中，只发一次块查询（`test_repeated_segment_reuses_same_blocks`）。
3. **收单只查帧数**（`test_edit_list_acceptance_reads_only_frame_counts`）：`POST /edit-lists`
   只发一次带 `frame_count` 的查询，不查 `material_blocks`、不读亮度；越界在收单时 422。
4. **读取途中覆盖**（`test_concurrent_overwrite_mid_read_uses_single_upload` /
   `test_overwrite_to_shorter_during_read_trips_bound`）：另一会话在首个块查询前提交同名覆盖，
   本次计算仍用钉住的上传（帧数、亮度都取自同一上传）；覆盖后新发起的计算读到新数据；边读边
   缩短素材也不会让钉住的计算越界。
5. **越界退回保留历史**（`test_out_of_range_read_rolls_back_and_keeps_history`，HTTP 演练同场景）：
   收单后素材被改短，重算返回 422（提示所据上传的帧数），此前清单仍可 `GET`，复看台账中已提交
   记录保持 `submitted`，无半成品清单落库。
6. **旧库读取**（`test_legacy_database_backfills_and_stays_usable`）：按第一版表结构建库并写入
   旧亮度，启动时自动补列并回填 upload + 块；旧素材可算出剪口跳变，且该旧库仍能接收全新素材。
7. **上传格式不变**：`POST /materials` 仍收 `brightness` 数组，响应仍为
   `material_id/frame_count/created_at`；同名覆盖生成递增 revision 的新上传。`/docs`、
   `/openapi.json`、`/health` 在真实 uvicorn 下均可访问。

## 余项 / 未完成
- **容器镜像未在本机实际构建**：环境里没有 Docker/Compose 可执行文件。已校验
  `docker-compose.yml` 可正常解析（8000 端口、`/data/fest.db`、命名卷），并以等价方式
  （仅复制 `app/`、独立数据目录、挂载路径）起真实 uvicorn 跑通全部 HTTP 演练；`docker compose
  up --build` 本身未在此环境执行。
- 窗口模型为**逐帧滑动窗口**（`stride` 可调）；若片方改用不重叠的分块窗口，传 `stride=N`。
- 旧上传与亮度块**只增不删**（保证进行中的计算可读、清单可复现）；未做保留期/清理任务。
- 未做用户鉴权与多写者并发控制；SQLite 单写者，多接片员同时上传时建议前置账号体系或将
  写入/计算放入队列。
- 未包含素材文件本身的管理，接口只消费逐帧亮度数值。
