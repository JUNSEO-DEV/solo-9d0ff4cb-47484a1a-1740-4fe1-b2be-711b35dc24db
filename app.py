#!/usr/bin/env python3
"""归档桶旧版本清理页 + 转发文件版本核对(Flask + SQLite)。

模拟带版本控制的归档桶:
- 每个对象有多个版本;删除标记(is_delete_marker=1, content=NULL)也是一种版本;
- 当前版 = version_num 最大的版本;当前版为删除标记时,对象视为"已删除";
- 撤销删除 = 删除当前删除标记,最近一版正文自动恢复为当前版;
- 清理页先预览"已过保留期的非当前版正文"清单,执行时只删清单里仍符合条件的版本;
- 某对象的历史正文全部清空后,才回收其删除标记;
- 可指定一个版本模拟删除失败,结果页展示实际删掉的版本与回收的正文大小。

转发文件版本核对(本次新增):
- 桶首页 ``/`` 与 ``/verify`` 提供"对象键 + 本地文件"核对入口(multipart POST);
- 以上传文件字节的 SHA-256 为待查摘要,对该对象每个版本"按版下载所得字节"
  (与 ``/download/<vid>`` 实际下发的 UTF-8 字节同一份 helper)计算 SHA-256 比对,
  列出全部匹配版号,并标明各版正文是否仍可下载;
- 清理回收正文时先留存摘要:``versions.content_sha256``(随空壳保留版号)
  以及独立的 ``version_digests`` 登记表(不带外键,对象/版本记录整体删除后仍可查);
- 旧数据卷升级走 ADD COLUMN 迁移并为有正文的旧版回填摘要;旧清理留下的
  "只剩版号、没有摘要"的空壳在核对结果中单列为"无法核对";
- ``digest_fail_version_id`` 可模拟摘要留存失败:该版正文保留、不进删除列表、
  不计入回收统计(用 SAVEPOINT 隔离本版留存写入);
- 核对路由在单个只读事务内读取版本与摘要登记,匹配版号与下载状态来自同一份
  已提交快照;清理执行(版本回收 + 摘要登记 + 标记/对象移除)仍在单个事务内提交。
"""
import datetime
import hashlib
import os
import sqlite3
import time

from flask import (Flask, Response, abort, g, redirect, render_template,
                   request, url_for)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "data", "archive.db"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
PORT = int(os.environ.get("PORT", "8000"))
# 自测钩子:清理每个版本前暂停指定秒数(默认 0,不影响正常运行),
# 用于在真实 HTTP 下制造"核对遇上清理"的交错窗口。
CLEANUP_STEP_DELAY = float(os.environ.get("CLEANUP_STEP_DELAY", "0") or "0")

app = Flask(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS versions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id        INTEGER NOT NULL REFERENCES objects(id) ON DELETE CASCADE,
    version_num      INTEGER NOT NULL,
    content          TEXT,                 -- NULL:删除标记,或正文已被回收
    content_sha256   TEXT,                 -- 正文字节 SHA-256;回收正文后仍保留
    is_delete_marker INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,        -- YYYY-MM-DD
    UNIQUE (object_id, version_num)
);
CREATE TABLE IF NOT EXISTS version_digests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    object_name  TEXT NOT NULL,            -- 对象键(对象整体移除后仍按名查询)
    version_num  INTEGER NOT NULL,
    sha256       TEXT NOT NULL,
    size         INTEGER,                  -- 正文 UTF-8 字节数
    source       TEXT NOT NULL DEFAULT 'reclaim',  -- seed/startup/backfill/reclaim
    recorded_at  TEXT NOT NULL,            -- 摘要留存日期 YYYY-MM-DD
    UNIQUE (object_name, version_num)
);
"""

# 内置演示数据:(相对今天的天数, 正文);正文为 None 表示删除标记。
SEED = [
    ("reports/q1.txt", [
        (-124, "Q1 财报草稿\n营收:1200 万\n支出:800 万\n(草稿,待修订)\n"),
        (-79, "Q1 财报修订版\n营收:1250 万\n支出:810 万\n(已修订,待终审)\n"),
        (-13, "Q1 财报终版\n营收:1253 万\n支出:812 万\n(终审通过,当前版)\n"),
    ]),
    ("notes/todo.txt", [
        (-155, "TODO v1:\n- 整理归档桶\n- 盘点旧版本\n"),
        (-63, "TODO v2:\n- 整理归档桶(进行中)\n- 编写清理页\n"),
        (-32, None),  # 删除标记:对象当前已删除
    ]),
    ("assets/logo.svg", [
        (-185, "<svg><!-- logo v1 草稿 --></svg>\n"),
        (-8, "<svg><!-- logo v2 定稿 --></svg>\n"),
    ]),
    ("docs/spec.md", [
        (-93, "# 清理页需求 v1\n- 预览过期版本\n- 回收删除标记\n"),
        (-44, None),  # 删除标记:对象当前已删除
    ]),
    ("data/fresh.txt", [
        (-13, "fresh v1:尚未过保留期\n"),
        (-2, "fresh v2:当前版\n"),
    ]),
]

# 核对表单字段名兼容(主契约为 object_key / file)。
KEY_FIELD_NAMES = ("object_key", "object_name", "key", "object")
FILE_FIELD_NAMES = ("file", "upload", "local_file")
# 摘要留存失败注入参数名兼容(主契约为 digest_fail_version_id)。
DIGEST_FAIL_FIELD_NAMES = (
    "digest_fail_version_id", "digest_fail_id", "fail_digest_version_id",
)


class DigestRetentionError(Exception):
    """模拟摘要留存失败(用于自测注入)。"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def today_iso():
    return datetime.date.today().isoformat()


def cutoff_date():
    """保留期截止日:早于此日期的版本视为已过保留期。"""
    return (datetime.date.today() - datetime.timedelta(days=RETENTION_DAYS)).isoformat()


def content_size(content):
    return len(content.encode("utf-8"))


def version_body_bytes(content):
    """按版下载实际下发的字节:正文以 UTF-8 编码(与下载响应同源)。"""
    return content.encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def seed(db):
    today = datetime.date.today()
    for name, versions in SEED:
        cur = db.execute("INSERT INTO objects(name) VALUES (?)", (name,))
        oid = cur.lastrowid
        for num, (offset, content) in enumerate(versions, start=1):
            db.execute(
                "INSERT INTO versions(object_id, version_num, content,"
                " is_delete_marker, created_at) VALUES (?,?,?,?,?)",
                (oid, num, content, 1 if content is None else 0,
                 (today + datetime.timedelta(days=offset)).isoformat()),
            )


def migrate(db):
    """旧数据卷升级:补齐新增列(幂等)。"""
    cols = {row["name"] for row in db.execute("PRAGMA table_info(versions)")}
    if "content_sha256" not in cols:
        db.execute("ALTER TABLE versions ADD COLUMN content_sha256 TEXT")


def upsert_digest(db, object_name, version_num, digest, size, source, recorded_at):
    """写入/更新可查询的摘要登记(对象整体移除后仍保留)。"""
    db.execute(
        "INSERT INTO version_digests(object_name, version_num, sha256, size,"
        " source, recorded_at) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(object_name, version_num) DO UPDATE SET"
        " sha256 = excluded.sha256, size = excluded.size,"
        " source = excluded.source, recorded_at = excluded.recorded_at",
        (object_name, version_num, digest, size, source, recorded_at),
    )


def index_content_digests(db, source):
    """为所有仍有正文的版本回填 versions.content_sha256 与摘要登记。

    既覆盖全新播种,也覆盖沿用的旧数据卷(有正文的旧版照常可核对)。
    """
    rows = db.execute(
        "SELECT v.id AS vid, o.name AS object_name, v.version_num AS num,"
        " v.content AS content, v.content_sha256 AS digest"
        " FROM versions v JOIN objects o ON o.id = v.object_id"
        " WHERE v.content IS NOT NULL"
    ).fetchall()
    recorded = today_iso()
    for r in rows:
        digest = sha256_hex(version_body_bytes(r["content"]))
        if r["digest"] is None:
            db.execute("UPDATE versions SET content_sha256=? WHERE id=?",
                       (digest, r["vid"]))
        upsert_digest(db, r["object_name"], r["num"], digest,
                      content_size(r["content"]), source, recorded)
    db.commit()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    migrate(db)
    if db.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 0:
        seed(db)
        db.commit()
    index_content_digests(db, "startup")
    db.close()


def eligible_versions(db):
    """已过保留期的非当前版正文(删除标记与已回收正文除外)。"""
    return db.execute(
        """
        SELECT v.*, o.name AS object_name
        FROM versions v JOIN objects o ON o.id = v.object_id
        WHERE v.is_delete_marker = 0
          AND v.content IS NOT NULL
          AND v.created_at < ?
          AND v.version_num < (SELECT MAX(version_num) FROM versions
                               WHERE object_id = v.object_id)
        ORDER BY o.name, v.version_num
        """,
        (cutoff_date(),),
    ).fetchall()


def cleanup_before_commit_hook():
    """自测/扩展钩子:清理事务提交前调用一次(默认无操作)。

    交错自测用它在"全部回收写入完成、尚未提交"的精确点挂起清理请求,
    让核对请求在同一时刻读取快照。
    """
    return None


# ---------------------------------------------------------------- 页面路由

@app.get("/")
def index():
    db = get_db()
    objects = db.execute("SELECT * FROM objects ORDER BY name").fetchall()
    versions = db.execute(
        "SELECT * FROM versions ORDER BY object_id, version_num").fetchall()
    by_obj = {}
    for v in versions:
        by_obj.setdefault(v["object_id"], []).append(v)
    rows = [(o, by_obj.get(o["id"], [])) for o in objects]
    return render_template("index.html", rows=rows,
                           retention=RETENTION_DAYS, cutoff=cutoff_date(),
                           size=content_size)


@app.get("/object/<int:oid>")
def object_page(oid):
    """读取对象当前版;当前版为删除标记时显示已删除。"""
    db = get_db()
    obj = db.execute("SELECT * FROM objects WHERE id=?", (oid,)).fetchone()
    if obj is None:
        abort(404)
    versions = db.execute(
        "SELECT * FROM versions WHERE object_id=? ORDER BY version_num",
        (oid,)).fetchall()
    current = versions[-1] if versions else None
    return render_template("object.html", obj=obj, versions=versions,
                           current=current, size=content_size)


@app.get("/download/<int:vid>")
def download(vid):
    """按版本下载正文(下发字节与核对哈希同源)。"""
    db = get_db()
    v = db.execute(
        "SELECT v.*, o.name AS object_name FROM versions v"
        " JOIN objects o ON o.id=v.object_id WHERE v.id=?", (vid,)).fetchone()
    if v is None:
        abort(404)
    if v["is_delete_marker"]:
        return Response(
            f"{v['object_name']} v{v['version_num']} 是删除标记,无正文\n",
            status=409, mimetype="text/plain; charset=utf-8")
    if v["content"] is None:
        return Response(
            f"{v['object_name']} v{v['version_num']} 的正文已被清理回收\n",
            status=410, mimetype="text/plain; charset=utf-8")
    fname = v["object_name"].replace("/", "_") + f".v{v['version_num']}.txt"
    return Response(
        version_body_bytes(v["content"]),
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.post("/object/<int:oid>/restore")
def restore(oid):
    """撤销删除:移除当前删除标记,恢复最近一版正文为当前版。"""
    db = get_db()
    current = db.execute(
        "SELECT * FROM versions WHERE object_id=?"
        " ORDER BY version_num DESC LIMIT 1", (oid,)).fetchone()
    if current is not None and current["is_delete_marker"]:
        db.execute("DELETE FROM versions WHERE id=?", (current["id"],))
        db.commit()
    return redirect(url_for("object_page", oid=oid))


@app.get("/cleanup/preview")
def cleanup_preview():
    """预览:列出所有已过保留期的非当前版正文(待删清单)。"""
    db = get_db()
    items = []
    for r in eligible_versions(db):
        item = dict(r)
        item["size"] = content_size(r["content"])
        items.append(item)
    total = sum(i["size"] for i in items)
    return render_template("preview.html", items=items, total=total,
                           retention=RETENTION_DAYS, cutoff=cutoff_date())


def load_verify_snapshot(db, object_key, uploaded_sha):
    """在同一只读事务内读取对象版本 + 摘要登记并完成比对。

    显式 ``BEGIN`` 让本请求的所有读取落在同一个 SQLite 快照上:
    即使核对期间清理事务提交,匹配版号与下载状态也必定来自同一份
    已提交数据(要么清理前、要么清理后,不会出现跨提交的混合结果)。
    """
    db.execute("BEGIN")
    try:
        obj = db.execute("SELECT * FROM objects WHERE name=?",
                         (object_key,)).fetchone()
        live = []
        if obj is not None:
            live = db.execute(
                "SELECT * FROM versions WHERE object_id=?"
                " ORDER BY version_num", (obj["id"],)).fetchall()
        archived = db.execute(
            "SELECT * FROM version_digests WHERE object_name=?"
            " ORDER BY version_num", (object_key,)).fetchall()

        records = {}
        for v in live:
            num = v["version_num"]
            rec = {
                "version_num": num,
                "vid": v["id"],
                "created_at": v["created_at"],
                "is_marker": bool(v["is_delete_marker"]),
                "has_body": v["content"] is not None,
                "sha": None,
                "state": None,
                "downloadable": False,
                "size": (content_size(v["content"])
                         if v["content"] is not None else None),
                "in_registry": False,
            }
            if rec["has_body"]:
                # 与 /download 下发字节完全同源,不以库内文本的其他编码为准。
                rec["sha"] = sha256_hex(version_body_bytes(v["content"]))
                rec["state"] = "body"
                rec["downloadable"] = True
            elif rec["is_marker"]:
                rec["state"] = "marker"
            elif v["content_sha256"]:
                rec["sha"] = v["content_sha256"].strip().lower()
                rec["state"] = "digest"
            else:
                # 旧数据卷中的回收空壳:只有版号,没有任何摘要。
                rec["state"] = "shell_no_digest"
            records[num] = rec

        for d in archived:
            num = d["version_num"]
            if num in records:
                rec = records[num]
                rec["in_registry"] = True
                if rec["state"] == "shell_no_digest":
                    # 版本行没带摘要列(理论上的旧行),登记表里有则补上。
                    rec["sha"] = d["sha256"].strip().lower()
                    rec["state"] = "digest"
            else:
                # 对象与版本记录已被整体移除,仅余摘要登记。
                records[num] = {
                    "version_num": num,
                    "vid": None,
                    "created_at": d["recorded_at"],
                    "is_marker": False,
                    "has_body": False,
                    "sha": d["sha256"].strip().lower(),
                    "state": "archive",
                    "downloadable": False,
                    "size": d["size"],
                    "in_registry": True,
                }
        db.commit()
    except Exception:
        db.rollback()
        raise

    ordered = [records[n] for n in sorted(records)]
    matches = [r for r in ordered
               if r["sha"] is not None and r["sha"] == uploaded_sha]
    unverifiable = [r for r in ordered if r["state"] == "shell_no_digest"]
    markers = [r for r in ordered if r["state"] == "marker"]
    return obj, ordered, matches, unverifiable, markers


@app.route("/verify", methods=["GET", "POST"])
def verify():
    """转发文件核对:填对象键 + 选本地文件,按下载字节 SHA-256 列匹配版号。"""
    if request.method == "GET":
        return render_template("verify.html", errors=[],
                               object_key=request.args.get("key", ""))

    object_key = ""
    for name in KEY_FIELD_NAMES:
        value = request.form.get(name)
        if value and value.strip():
            object_key = value.strip()
            break

    upload = None
    for name in FILE_FIELD_NAMES:
        candidate = request.files.get(name)
        if candidate is not None and candidate.filename:
            upload = candidate
            break

    errors = []
    if not object_key:
        errors.append("请填写对象键(桶内对象名,例如 reports/q1.txt)。")
    if upload is None:
        errors.append("请选择要核对的本地转发文件。")
    if errors:
        return render_template("verify.html", errors=errors,
                               object_key=object_key), 400

    uploaded = upload.read()
    uploaded_sha = sha256_hex(uploaded)
    db = get_db()
    obj, records, matches, unverifiable, markers = load_verify_snapshot(
        db, object_key, uploaded_sha)
    return render_template(
        "verify_result.html",
        object_key=object_key,
        upload_name=upload.filename,
        upload_size=len(uploaded),
        uploaded_sha=uploaded_sha,
        obj=obj,
        records=records,
        matches=matches,
        unverifiable=unverifiable,
        markers=markers,
    )


@app.post("/cleanup/execute")
def cleanup_execute():
    """执行清理:只删清单里仍符合条件的版本;先留摘要再回收正文;之后回收标记。"""
    db = get_db()
    manifest_ids = request.form.getlist("version_ids", type=int)
    fail_id = request.form.get("fail_version_id", type=int)  # 模拟正文删除失败
    digest_fail_id = None
    for name in DIGEST_FAIL_FIELD_NAMES:
        digest_fail_id = request.form.get(name, type=int)
        if digest_fail_id is not None:
            break
    cutoff = cutoff_date()
    deleted, failed, skipped, digest_failed = [], [], [], []
    reclaimed = 0
    digests_retained = 0
    try:
        # 显式开启外层事务:下面每个版本用 SAVEPOINT 做失败隔离,
        # 但只有函数末尾的 db.commit() 才统一发布;避免最外层
        # SAVEPOINT 的 RELEASE 被 SQLite 当作提交,保证清理对核对/下载
        # 呈现为"整份已提交数据"的一次切换。
        db.execute("BEGIN")
        for vid in manifest_ids:
            v = db.execute(
                "SELECT v.*, o.name AS object_name,"
                " (SELECT MAX(version_num) FROM versions"
                "  WHERE object_id=v.object_id) AS max_num"
                " FROM versions v JOIN objects o ON o.id=v.object_id"
                " WHERE v.id=?", (vid,)).fetchone()
            if v is None:
                skipped.append({"id": vid, "object_name": "-",
                                "version_num": "-", "reason": "版本不存在"})
                continue
            # 执行时重新校验:只删仍符合条件的版本
            reason = None
            if v["is_delete_marker"]:
                reason = "删除标记不在清理范围"
            elif v["content"] is None:
                reason = "正文已被回收"
            elif v["version_num"] >= v["max_num"]:
                reason = "已成为当前版本"
            elif v["created_at"] >= cutoff:
                reason = "未过保留期"
            if reason is not None:
                skipped.append({"id": vid, "object_name": v["object_name"],
                                "version_num": v["version_num"],
                                "reason": reason})
                continue
            size = content_size(v["content"])
            if fail_id is not None and vid == fail_id:
                failed.append({"id": vid, "object_name": v["object_name"],
                               "version_num": v["version_num"], "size": size,
                               "reason": "模拟删除失败(按指定跳过)"})
                continue

            # 1) 先留存摘要(版本列 + 独立登记表),2) 再把正文置 NULL。
            # 每个版本一个 SAVEPOINT:留存失败只回滚本版,正文保留、统计跳过。
            digest = sha256_hex(version_body_bytes(v["content"]))
            savepoint = f"digest_retain_{vid}"
            db.execute(f"SAVEPOINT {savepoint}")
            retention_error = None
            try:
                upsert_digest(db, v["object_name"], v["version_num"], digest,
                              size, "reclaim", today_iso())
                db.execute(
                    "UPDATE versions SET content_sha256=? WHERE id=?",
                    (digest, vid))
                if digest_fail_id is not None and vid == digest_fail_id:
                    raise DigestRetentionError(
                        f"模拟摘要留存失败(指定版本 id={vid})")
                db.execute("UPDATE versions SET content=NULL WHERE id=?",
                           (vid,))
                db.execute(f"RELEASE SAVEPOINT {savepoint}")
            except DigestRetentionError as exc:
                retention_error = str(exc)
            except sqlite3.Error as exc:  # 真实留存写入失败同样按本版失败处理
                retention_error = f"摘要留存写入失败:{exc}"

            if retention_error is not None:
                try:
                    db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    db.execute(f"RELEASE SAVEPOINT {savepoint}")
                except sqlite3.Error:
                    pass
                digest_failed.append({
                    "id": vid, "object_name": v["object_name"],
                    "version_num": v["version_num"], "size": size,
                    "reason": retention_error + ";正文保留,不计入回收统计"})
                continue

            reclaimed += size
            digests_retained += 1
            deleted.append({"id": vid, "object_name": v["object_name"],
                            "version_num": v["version_num"], "size": size})
            if CLEANUP_STEP_DELAY > 0:
                time.sleep(CLEANUP_STEP_DELAY)

        # 历史正文全部清空后,才回收删除标记
        markers = []
        removed_objects = []
        for o in db.execute("SELECT * FROM objects").fetchall():
            vs = db.execute(
                "SELECT * FROM versions WHERE object_id=?"
                " ORDER BY version_num", (o["id"],)).fetchall()
            if not vs or not vs[-1]["is_delete_marker"]:
                continue
            if any(x["content"] is not None for x in vs):
                continue  # 仍有历史正文(含摘要留存失败而保留的正文),不回收
            db.execute("DELETE FROM versions WHERE object_id=?"
                       " AND is_delete_marker=1", (o["id"],))
            markers.append(o["name"])
            # 删除标记回收后,对象只剩"正文已回收"的空版本记录,
            # 连同对象一起移除,彻底腾出空间;摘要登记在 version_digests 中保留。
            left = db.execute(
                "SELECT COUNT(*) AS c FROM versions"
                " WHERE object_id=? AND content IS NOT NULL",
                (o["id"],)).fetchone()["c"]
            if left == 0:
                db.execute("DELETE FROM objects WHERE id=?", (o["id"],))
                removed_objects.append(o["name"])
        cleanup_before_commit_hook()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return render_template("result.html", deleted=deleted, failed=failed,
                           skipped=skipped, digest_failed=digest_failed,
                           digests_retained=digests_retained,
                           reclaimed=reclaimed,
                           markers=markers, removed_objects=removed_objects)


@app.post("/admin/reset")
def admin_reset():
    """重置演示数据(便于重复实测);摘要登记一并清空后重建。"""
    db = get_db()
    db.execute("DELETE FROM versions")
    db.execute("DELETE FROM objects")
    db.execute("DELETE FROM version_digests")
    seed(db)
    db.commit()
    index_content_digests(db, "seed")
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
