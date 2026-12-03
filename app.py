#!/usr/bin/env python3
"""归档桶旧版本清理页(Flask + SQLite)。

模拟带版本控制的归档桶:
- 每个对象有多个版本;删除标记(is_delete_marker=1, content=NULL)也是一种版本;
- 当前版 = version_num 最大的版本;当前版为删除标记时,对象视为"已删除";
- 撤销删除 = 删除当前删除标记,最近一版正文自动恢复为当前版;
- 清理页先预览"已过保留期的非当前版正文"清单,执行时只删清单里仍符合条件的版本;
- 某对象的历史正文全部清空后,才回收其删除标记;
- 可指定一个版本模拟删除失败,结果页展示实际删掉的版本与回收的正文大小。
"""
import datetime
import os
import sqlite3

from flask import (Flask, Response, abort, g, redirect, render_template,
                   request, url_for)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "data", "archive.db"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
PORT = int(os.environ.get("PORT", "8000"))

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
    is_delete_marker INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,        -- YYYY-MM-DD
    UNIQUE (object_id, version_num)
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


def cutoff_date():
    """保留期截止日:早于此日期的版本视为已过保留期。"""
    return (datetime.date.today() - datetime.timedelta(days=RETENTION_DAYS)).isoformat()


def content_size(content):
    return len(content.encode("utf-8"))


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


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 0:
        seed(db)
        db.commit()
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
    """按版本下载正文。"""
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
        v["content"], mimetype="text/plain; charset=utf-8",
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


@app.post("/cleanup/execute")
def cleanup_execute():
    """执行清理:只删清单里仍符合条件的版本;之后回收删除标记。"""
    db = get_db()
    manifest_ids = request.form.getlist("version_ids", type=int)
    fail_id = request.form.get("fail_version_id", type=int)  # 模拟删除失败
    cutoff = cutoff_date()
    deleted, failed, skipped = [], [], []
    reclaimed = 0
    try:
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
            db.execute("UPDATE versions SET content=NULL WHERE id=?", (vid,))
            reclaimed += size
            deleted.append({"id": vid, "object_name": v["object_name"],
                            "version_num": v["version_num"], "size": size})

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
                continue  # 仍有历史正文,不回收
            db.execute("DELETE FROM versions WHERE object_id=?"
                       " AND is_delete_marker=1", (o["id"],))
            markers.append(o["name"])
            # 删除标记回收后,对象只剩"正文已回收"的空版本记录,
            # 连同对象一起移除,彻底腾出空间
            left = db.execute(
                "SELECT COUNT(*) AS c FROM versions"
                " WHERE object_id=? AND content IS NOT NULL",
                (o["id"],)).fetchone()["c"]
            if left == 0:
                db.execute("DELETE FROM objects WHERE id=?", (o["id"],))
                removed_objects.append(o["name"])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return render_template("result.html", deleted=deleted, failed=failed,
                           skipped=skipped, reclaimed=reclaimed,
                           markers=markers, removed_objects=removed_objects)


@app.post("/admin/reset")
def admin_reset():
    """重置演示数据(便于重复实测)。"""
    db = get_db()
    db.execute("DELETE FROM versions")
    db.execute("DELETE FROM objects")
    seed(db)
    db.commit()
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
