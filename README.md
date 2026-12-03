# 归档桶旧版本清理 + 转发文件版本核对

用 Flask + SQLite 模拟带版本控制的归档桶,内置多版本对象与删除标记,提供网页读取、
按版下载、撤销删除、两阶段过期版本清理,以及**转发文件按 SHA-256 核对对应版本**的入口。

## 本次新增:转发文件版本核对

归档员收到一个转发文件后,在**桶首页 `/` 的"转发文件核对入口"**(或独立页 `/verify`)
填写**对象键**、选择**本地文件**并提交(`multipart/form-data`,字段主契约为
`object_key` + `file`;另兼容 `object_name/key/object` 与 `upload/local_file` 字段名)。

核对规则:

1. 计算上传文件原始字节的 SHA-256。
2. 对该对象键下的**每一个版本**,取"按版下载所得字节"——与 `/download/<vid>`
   实际下发完全同源的 `content.encode("utf-8")`(由同一个 `version_body_bytes()`
   生成)——计算 SHA-256 并比对。
3. 结果页列出**所有匹配版号**(内容相同的多个版本会同时命中),每行用
   `data-state` / `data-downloadable` 标明该版正文当前能否下载:
   - `body`(有正文):当场按下载字节现算摘要,`downloadable=yes`,给出按版下载链接(HTTP 200);
   - `digest`(正文已回收、版本行仍在且留有摘要):与留存摘要一致即命中,
     `downloadable=no`,按版下载返回 410;
   - `archive`(对象与版本记录已随清理整体移除,仅余摘要登记表):仍可命中,
     `downloadable=no`;
   - `marker`(删除标记):本无正文,不参与字节比对,单独列示(下载 409);
   - `shell_no_digest`(旧数据卷里只剩版号、没有摘要的回收空壳):
     **单列为"无法核对"**,不出现在匹配列表。
4. 结果页另附"全部版本审计表",逐版给出状态、完整 SHA-256 与下载状态,
   便于人工复核。

### 摘要留存与旧数据卷兼容

- `versions` 新增 `content_sha256 TEXT` 列;新增独立登记表
  `version_digests(object_name, version_num, sha256, size, source, recorded_at,
  UNIQUE(object_name, version_num))`。该表**不带外键**,清理把对象/版本行整体
  删除后,摘要与版号仍在,核对照常可查。
- 启动时 `init_db()` 幂等迁移:旧库自动 `ALTER TABLE versions ADD COLUMN
  content_sha256`、建 `version_digests`,并为所有仍有正文的旧版回填摘要与登记
  ("沿用旧数据卷,有正文的旧版照常核对")。
- 清理每版的顺序变为:**先在 SAVEPOINT 内写入摘要(版本列 + 登记表)→ 再把
  `content` 置 NULL**。摘要留存失败(真实 SQLite 错误,或表单
  `digest_fail_version_id` 注入的模拟失败)时,回滚本版留存写入、**正文保留**,
  该版进入结果页"摘要留存失败"列表,**不进实际删除列表、不计入回收字节/版数**;
  其余版本照常清理。兼容字段名 `digest_fail_id` / `fail_digest_version_id`。
- 事务与快照:清理执行显式 `BEGIN` 外层事务,六个版本的回收、摘要登记、
  删除标记回收、空对象移除与最终 `commit()` 原子发布(每版 SAVEPOINT 只做
  单版失败隔离)。核对路由用显式 `BEGIN` 只读事务一次性读取版本与摘要登记后再
  比对渲染——**匹配版号与下载状态来自同一份已提交快照**;核对进行中若清理提交,
  看到的要么是清理前、要么是清理后,不会出现跨提交的混合结果。

## 实现

### 数据模型(SQLite,`data/archive.db`;Docker 中为命名卷 `archive-data:/app/data`)

- `objects(id, name UNIQUE)` — 归档对象。
- `versions(id, object_id FK CASCADE, version_num, content, content_sha256,
  is_delete_marker, created_at, UNIQUE(object_id, version_num))`:
  - **删除标记**:`is_delete_marker=1` 且 `content=NULL`,本身也是一种版本;
  - **正文已回收**:`content=NULL` 且非删除标记(清理后的空壳记录,`content_sha256` 保留);
  - **当前版** = 该对象 `version_num` 最大的版本;当前版为删除标记时对象视为"已删除"。
- `version_digests(...)` — 摘要登记表,对象整体移除后仍可查询的摘要 + 版号。
- 内置 5 个演示对象(共 12 个版本:10 份正文 + 2 个删除标记),日期按启动当天
  相对生成,默认保留期 30 天(`RETENTION_DAYS` 可调)。

### 页面与路由

| 路由 | 说明 |
| --- | --- |
| `GET /` | 对象列表 + **首页核对入口表单**;各版本类型/大小/SHA-256 前 12 位/日期/是否当前版/按版下载 |
| `GET /verify` | 独立核对页(支持 `?key=` 预填对象键) |
| `POST /verify` | 上传本地文件核对;校验失败返回 400 与错误提示,成功渲染匹配/无法核对/审计结果 |
| `GET /object/<id>` | 读当前版;当前版是删除标记时显示"已删除";提供"用转发文件核对本对象"链接 |
| `GET /download/<vid>` | 按版本下载正文(字节即核对哈希基准;删除标记 409,已回收 410,版本不存在 404) |
| `POST /object/<id>/restore` | 撤销删除:移除当前删除标记,最近一版正文恢复为当前版 |
| `GET /cleanup/preview` | 预览已过保留期的非当前版正文清单(可勾选;可填正文删除失败 ID、摘要留存失败 ID) |
| `POST /cleanup/execute` | 执行清理:逐条重新校验 → 留摘要 → 回收正文 → 回收标记/移除空对象;输出删除/正文失败/摘要失败/跳过与回收统计 |
| `POST /admin/reset` | 重置演示数据(对象、版本、摘要登记全部清空后重新播种并重建摘要) |

### 清理语义

1. **预览**:列出"创建日期早于截止日 + 非当前版 + 非删除标记 + 正文未回收"的版本及合计大小。
2. **执行**:对清单中每个版本**逐条重新查询校验**,仍符合条件才处理
   (预览后若被撤销删除恢复为当前版,执行时跳过)。
3. **摘要先行**:回收前计算与下载同源的 SHA-256,写入 `versions.content_sha256`
   与 `version_digests`;留存失败则该版正文保留并在统计中跳过(可用
   `digest_fail_version_id` 模拟)。
4. **回收**:摘要落库成功后把 `content` 置 NULL,累计回收字节数(UTF-8)与成功版数。
5. **删除标记回收**:仅当某对象的历史正文全部清空(无任何版本带正文;摘要失败
   保留的正文会阻止回收)且当前版是删除标记时,才删除其删除标记;之后对象若只剩
   空壳版本记录,连同对象整体移除;摘要登记不受影响。
6. 整个执行在一个显式事务内完成,异常回滚。
7. 另有 `CLEANUP_STEP_DELAY` 环境变量(秒,默认 0)与
   `cleanup_before_commit_hook()` 模块钩子,仅用于交错自测制造提交前窗口。

## 运行

```bash
docker compose up --build     # http://localhost:8000 (命名卷 archive-data 持久化)
```

本地直跑(本环境实测方式;Python 3.11):

```bash
python3 -m venv /tmp/archive-venv && /tmp/archive-venv/bin/pip install -r requirements.txt
DB_PATH=/workspace/data/archive.db PORT=8000 /tmp/archive-venv/bin/python app.py
# 或系统 Python 装好 flask==3.1.3 后: python app.py(端口 PORT,默认 8000)
```

## 实测结果(本环境:Python 3.11.2 + Flask 3.1.3 + Werkzeug 3.1.9,SQLite 随 Python)

四个脚本合计 **88 项检查全部通过**,应用日志 0 个 Traceback、0 个 5xx。

| 脚本 | 检查数 | 方式 | 结果 |
| --- | --- | --- | --- |
| `scripts/test_flow.py`(原有回归) | 22 | 真实 HTTP 打 `:8000`,A 正常清理 / B 预览后恢复 / C 正文删除失败 | 全部通过 |
| `scripts/test_verify.py`(新增) | 41 | 真实 HTTP multipart 表单,D 清理前核对 11 项、E 清理后同一文件 15 项、G 摘要留存失败 15 项 | 全部通过 |
| `scripts/test_interleave.py`(新增) | 13 | 进程内真实路由 + 真实 SQLite 文件,提交前屏障 + 8 并发核对 + 3 轮交替 | 全部通过 |
| `scripts/test_legacy_volume.py`(新增) | 12 | 构造旧 schema/旧清理产物库 → 拉起新应用 → 迁移与核对 | 全部通过 |

复现:

```bash
# 先启动应用于 :8000(见上),然后:
python3 scripts/test_flow.py        http://127.0.0.1:8000   # 22 项
python3 scripts/test_verify.py      http://127.0.0.1:8000   # 41 项
python3 scripts/test_legacy_volume.py                       # 自带临时旧库与子进程服务(12 项)
/tmp/archive-venv/bin/python scripts/test_interleave.py      # 需 flask 的解释器(13 项)
```

### 网页试查:清理前后的同一文件(真实表单,`:8000`)

用 `/download/<q1 v1>` 取得的 66 字节正文保存为转发文件
`forwarded-q1-v1.txt`(SHA-256 `c5852eb1…b1a04ec593…`,与库内摘要一致):

- **清理前**首页表单提交 `object_key=reports/q1.txt` + 该文件:
  命中 **v1**,`data-state=body`、`data-downloadable=yes`,结果页含下载链接 `/download/229`。
  同法 `notes/todo.txt` v1(45 B,`00fe3c7a…`)清理前命中 v1、可下载。
- 经清理预览表单勾选 6 个过期版并执行:实际删除 6 版、回收 **337 B**(与清单合计
  一致)、**摘要留存成功 6 版**、摘要失败 0;`notes/todo.txt`、`docs/spec.md`
  删除标记回收且空对象整体移除。
- **清理后用同一文件再提交同一表单**:
  - `reports/q1.txt` 的同一文件仍命中 **v1**,状态 `digest`、
    `data-downloadable=no`;`GET /download/229` → **410**;
  - `notes/todo.txt` 的同一文件仍命中 **v1**,状态 `archive`、无 vid
    (objects/versions 行已随对象移除,`/download/232` → 404),
    凭 `version_digests` 登记照常匹配;
  - 当前版 `reports/q1.txt v3` 清理后仍 200 可下载,其文件核对命中 v3/可下载。

### 摘要留存失败自测(G)

- 注入 `digest_fail_version_id=<assets/logo.svg v1 的 vid>`:该版进入
  `digest-failed` 列表(结果页有独立区块与"正文保留,不计入回收统计"原因),
  不在删除列表、计数为其余 5 版;回收字节 `302 = 337 − 35`(失败版 logo v1 为 35 B)
  与统计一致;该版下载仍 200 且字节不变,
  核对命中 v1/可下载;其余 5 版摘要正常留存并可经摘要命中。
- 再令 `notes/todo.txt v1` 摘要失败:其 45 B 正文保留可下载;因对象仍有正文,
  该对象当前删除标记**不被回收**(markers 仅 `docs/spec.md`),对象页仍显示"已删除";
  同对象已回收的 v2 则凭摘要命中 v2/不可下载。

### 清理交错自测(I,确定性)

`test_interleave.py` 用 `cleanup_before_commit_hook` 把清理线程挂在
"6 版回收/摘要/标记/对象删除全部写入完成、`commit()` 之前"的精确点,
此刻 8 个并发 `/verify` 全部返回 200 且一致读到**清理前已提交快照**
(q1 v1 = `body/yes`,审计表同行状态一致,无跨提交混合);
放行提交后,同一文件核对变为 q1 v1 = `digest/no`,`/download` 410,v3 不受影响;
另跑 3 轮 reset→清理→核对交替,均为 `body/yes → digest/no`。

> 该自测在开发中真实暴露并修复了一个事务边界缺陷:初版用每版
> `SAVEPOINT … RELEASE` 包裹摘要留存,在没有显式外层 `BEGIN` 时,
> 最外层 savepoint 的 `RELEASE` 会被 SQLite 当作提交,导致每版回收提前对外可见
> (屏障点的核对已读到清理后状态)。改为清理入口显式 `BEGIN`、savepoint 仅做
> 单版回滚隔离后,屏障测试稳定通过;该修复同时保证了"清理对核对呈现一次原子切换"。

### 旧数据卷实测(L)

- 脚本用基线旧 schema(无 `content_sha256`、无 `version_digests`)播种并按旧
  清理逻辑产出"6 版正文置 NULL、todo/spec 整体移除"的旧库;新应用启动自动迁移:
  列与表补齐,4 份幸存正文(q1 v3、logo v2、fresh v1/v2)全部回填摘要与登记。
  核对:q1 v3 文件命中 v3/可下载;q1 v1 原始字节零匹配且 v1/v2 列入"无法核对";
  logo v1 列入"无法核对";旧空壳下载 410。
- 另用 `git show HEAD:` 取出**基线旧应用**在 `/tmp/oldvol/archive.db` 上真实跑了
  一次旧清理(回收 337 B、标记回收 todo/spec、q1 v1 → 410),再用新应用指向
  同一数据卷启动:迁移与上述结果完全一致(摘要登记 4 行)。

### Docker Compose 说明

本沙箱**没有 docker 可执行文件、没有守护进程/socket,当前用户也无 root**,
因此 `docker compose up --build` 未能在本机实机运行;`docker-compose.yml`
已用 YAML 解析校验(服务 `web`、端口 `8000:8000`、命名卷 `archive-data:/app/data`、
`RETENTION_DAYS=30`),`Dockerfile` 的 `COPY app.py .` 与 `COPY templates ./templates`
覆盖本次新增的全部模板(含 `_verify_form.html`、`verify.html`、`verify_result.html`),
新代码只用标准库 + `flask`(`requirements.txt` 未变)。应用以与容器相同的入口
`python app.py`、相同 `DB_PATH/PORT` 语义在本机 `:8000` 实测通过;Docker 实跑留待
有守护进程的环境复现(命令即文首 `docker compose up --build`)。

## 未完成项 / 限制

- 本环境无 Docker 守护进程,Compose 仅做静态校验,未实机 `docker compose up`;
  容器内运行时行为以同入口本地实测 + 迁移/测试脚本间接覆盖。
- 无认证与权限控制,`/admin/reset`、清理接口公开,仅作演示。
- 正文直接存 SQLite,未接真实对象存储;无大文件/分块/流式哈希(核对会把上传文件
  与版正文读入内存;演示数据均为小文本)。
- 保留期按自然日、以服务运行当天计算,未处理时区。
- 正文删除失败与摘要留存失败的模拟一次各只能指定一个版本 ID(表单各一个字段)。
- 无多进程/多副本部署;SQLite 单写者,并发交错的一致性由单事务快照与原子提交保证,
  但高并发写会遇到 `database is locked`(连接默认 busy timeout 5s)。
- 无审计日志、列表无分页;撤销删除只移除最新一个删除标记(连续多次标记需多次撤销)。
- 核对以 UTF-8 文本正文的下载字节为准;若未来接入二进制对象,需让下载与哈希
  统一走原始字节通道(当前 `version_body_bytes` 已是该单一出口)。
