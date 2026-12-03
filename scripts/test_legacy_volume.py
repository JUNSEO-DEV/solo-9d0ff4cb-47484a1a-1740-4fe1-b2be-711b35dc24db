#!/usr/bin/env python3
"""旧数据卷升级自测(仅标准库;会用带 Flask 的解释器拉起真实新应用)。

流程:
1. 在临时目录用【基线旧版 schema】(versions 无 content_sha256、
   无 version_digests 表)播种与 app.py 相同的演示数据;
2. 按【旧清理逻辑】执行一次场景 A:6 个过期版 content 置 NULL(不写摘要),
   notes/todo.txt、docs/spec.md 的删除标记回收并整体移除对象;
   留下 reports/q1.txt v1/v2、assets/logo.svg v1 这种"只剩版号"的空壳;
3. 用当前 /workspace/app.py(新代码)以 DB_PATH 指向该旧库启动;
   启动迁移应 ADD COLUMN + 建摘要表 + 为有正文的旧版回填摘要;
4. 真实 HTTP 核对:
   - 有正文的旧版(q1 v3)照常命中、可下载;
   - 无摘要旧空壳(q1 v1/v2、logo v1)进入"无法核对",不出现在匹配里;
   - 迁移后数据库里摘要列/登记表已补齐。

运行: python3 scripts/test_legacy_volume.py
可选环境变量: SERVER_PYTHON=<带 flask 的 python>; PORT=<端口>
"""
import datetime
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "app.py")
FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


# 与 app.py SEED 完全一致的演示正文(用于构造旧卷和上传比对)。
SEED = [
    ("reports/q1.txt", [
        (-124, "Q1 财报草稿\n营收:1200 万\n支出:800 万\n(草稿,待修订)\n"),
        (-79, "Q1 财报修订版\n营收:1250 万\n支出:810 万\n(已修订,待终审)\n"),
        (-13, "Q1 财报终版\n营收:1253 万\n支出:812 万\n(终审通过,当前版)\n"),
    ]),
    ("notes/todo.txt", [
        (-155, "TODO v1:\n- 整理归档桶\n- 盘点旧版本\n"),
        (-63, "TODO v2:\n- 整理归档桶(进行中)\n- 编写清理页\n"),
        (-32, None),
    ]),
    ("assets/logo.svg", [
        (-185, "<svg><!-- logo v1 草稿 --></svg>\n"),
        (-8, "<svg><!-- logo v2 定稿 --></svg>\n"),
    ]),
    ("docs/spec.md", [
        (-93, "# 清理页需求 v1\n- 预览过期版本\n- 回收删除标记\n"),
        (-44, None),
    ]),
    ("data/fresh.txt", [
        (-13, "fresh v1:尚未过保留期\n"),
        (-2, "fresh v2:当前版\n"),
    ]),
]

OLD_SCHEMA = """
CREATE TABLE objects (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE versions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id        INTEGER NOT NULL REFERENCES objects(id) ON DELETE CASCADE,
    version_num      INTEGER NOT NULL,
    content          TEXT,
    is_delete_marker INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    UNIQUE (object_id, version_num)
);
"""


def build_legacy_volume(db_path):
    """构造旧版应用产出的数据卷:旧 schema + 旧清理后的状态。"""
    today = datetime.date.today()
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    db.executescript(OLD_SCHEMA)
    for name, versions in SEED:
        cur = db.execute("INSERT INTO objects(name) VALUES (?)", (name,))
        oid = cur.lastrowid
        for num, (offset, content) in enumerate(versions, start=1):
            db.execute(
                "INSERT INTO versions(object_id, version_num, content,"
                " is_delete_marker, created_at) VALUES (?,?,?,?,?)",
                (oid, num, content, 1 if content is None else 0,
                 (today + datetime.timedelta(days=offset)).isoformat()))
    cutoff = (today - datetime.timedelta(days=30)).isoformat()
    # 旧清理场景 A:6 个过期非当前版正文直接置 NULL(无摘要留存)。
    rows = db.execute(
        """
        SELECT v.id FROM versions v JOIN objects o ON o.id=v.object_id
        WHERE v.is_delete_marker=0 AND v.content IS NOT NULL
          AND v.created_at < ?
          AND v.version_num < (SELECT MAX(version_num) FROM versions
                               WHERE object_id=v.object_id)
        """, (cutoff,)).fetchall()
    assert len(rows) == 6, f"legacy fixture eligible={len(rows)}"
    for (vid,) in rows:
        db.execute("UPDATE versions SET content=NULL WHERE id=?", (vid,))
    # 旧标记回收 + 空对象整体移除(与基线 app.py 语义一致)。
    for o in db.execute("SELECT * FROM objects").fetchall():
        vs = db.execute(
            "SELECT * FROM versions WHERE object_id=? ORDER BY version_num",
            (o["id"],)).fetchall()
        if not vs or not vs[-1]["is_delete_marker"]:
            continue
        if any(x[3] is not None for x in vs):  # content 列索引 3
            continue
        db.execute("DELETE FROM versions WHERE object_id=? AND is_delete_marker=1",
                   (o["id"],))
        left = db.execute(
            "SELECT COUNT(*) FROM versions WHERE object_id=? AND content IS NOT NULL",
            (o["id"],)).fetchone()[0]
        if left == 0:
            db.execute("DELETE FROM objects WHERE id=?", (o["id"],))
    db.commit()
    db.close()


def http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError:
        return 0, ""


def verify_upload(base, key, payload, filename="f.txt"):
    boundary = "----legacy" + hashlib.sha1(os.urandom(16)).hexdigest()
    chunks = [
        f"--{boundary}".encode(),
        b'Content-Disposition: form-data; name="object_key"', b"",
        key.encode(),
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"'.encode(),
        b"Content-Type: application/octet-stream", b"", payload,
        f"--{boundary}--".encode(),
    ]
    body = b"\r\n".join(chunks)
    req = urllib.request.Request(
        base + "/verify", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def match_nums(html):
    out = []
    for m in re.finditer(r'<li class="match"([^>]*)>', html, re.S):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
        out.append(a)
    return out


def unverifiable_nums(html):
    return [int(x) for x in re.findall(
        r'<li class="unverifiable"[^>]*data-version-num="(\d+)"', html, re.S)]


def main():
    tmpdir = tempfile.mkdtemp(prefix="legacy-vol-")
    db_path = os.path.join(tmpdir, "archive.db")
    build_legacy_volume(db_path)

    # 构造后先确认它确实是"旧卷":无新列、无摘要表,且 q1 v1 已空壳。
    raw = sqlite3.connect(db_path)
    cols = [r[1] for r in raw.execute("PRAGMA table_info(versions)")]
    tables = [r[0] for r in raw.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    q1v1 = raw.execute(
        "SELECT v.content FROM versions v JOIN objects o ON o.id=v.object_id"
        " WHERE o.name='reports/q1.txt' AND v.version_num=1").fetchone()[0]
    raw.close()
    check("L0 夹具是旧 schema(无 content_sha256/version_digests)",
          "content_sha256" not in cols and "version_digests" not in tables,
          f"cols={cols} tables={tables}")
    check("L1 旧清理已把 q1 v1 正文清空(无摘要)", q1v1 is None)
    gone = sqlite3.connect(db_path).execute(
        "SELECT COUNT(*) FROM objects WHERE name IN ('notes/todo.txt','docs/spec.md')"
    ).fetchone()[0]
    check("L2 旧清理已整体移除 todo/spec 对象", gone == 0, f"remaining={gone}")

    py = os.environ.get("SERVER_PYTHON")
    if not py or not os.path.exists(py):
        py = "/tmp/archive-venv/bin/python" if os.path.exists(
            "/tmp/archive-venv/bin/python") else sys.executable
    port = int(os.environ.get("PORT", "8017"))
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    env = dict(os.environ, DB_PATH=db_path, PORT=str(port))
    proc = subprocess.Popen([py, APP], stdout=logf, stderr=subprocess.STDOUT,
                           env=env, cwd=REPO)
    base = f"http://127.0.0.1:{port}"
    try:
        up = False
        for _ in range(40):
            st, _ = http_get(base + "/")
            if st == 200:
                up = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        check("L3 新应用已在旧数据卷上启动(迁移成功)", up,
              f"poll={proc.poll()}")
        if not up:
            print(open(os.path.join(tmpdir, "server.log")).read()[-2000:])
            sys.exit(1)

        # 启动迁移后的库状态。
        mig = sqlite3.connect(db_path)
        cols2 = [r[1] for r in mig.execute("PRAGMA table_info(versions)")]
        has_table = mig.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='version_digests'"
        ).fetchone()[0]
        backfilled = mig.execute(
            "SELECT COUNT(*) FROM versions WHERE content IS NOT NULL"
            " AND content_sha256 IS NOT NULL").fetchone()[0]
        body_count = mig.execute(
            "SELECT COUNT(*) FROM versions WHERE content IS NOT NULL").fetchone()[0]
        registry = mig.execute("SELECT COUNT(*) FROM version_digests").fetchone()[0]
        mig.close()
        check("L4 迁移补齐 content_sha256 列与 version_digests 表",
              "content_sha256" in cols2 and has_table == 1, f"cols={cols2}")
        check("L5 旧卷中有正文的旧版全部回填摘要并登记",
              backfilled == body_count and registry == body_count and body_count == 4,
              f"bodies={body_count} backfilled={backfilled} registry={registry}")

        q1 = dict((n, vs) for n, vs in SEED)["reports/q1.txt"]
        q1_v1_bytes = q1[0][1].encode("utf-8")
        q1_v3_bytes = q1[2][1].encode("utf-8")
        logo_v1_bytes = SEED[2][1][0][1].encode("utf-8")

        st, html = verify_upload(base, "reports/q1.txt", q1_v3_bytes, "q1-v3.txt")
        ms = match_nums(html)
        check("L6 旧卷有正文的当前版 q1 v3 照常核对命中且可下载",
              st == 200 and len(ms) == 1 and ms[0].get("data-version-num") == "3"
              and ms[0].get("data-downloadable") == "yes",
              f"status={st} matches={[m.get('data-version-num') for m in ms]}")

        st, html = verify_upload(base, "reports/q1.txt", q1_v1_bytes, "q1-v1.txt")
        ms = match_nums(html)
        unv = unverifiable_nums(html)
        check("L7 旧空壳 q1 v1 不参与匹配",
              st == 200 and all(m.get("data-version-num") != "1" for m in ms),
              f"matches={[m.get('data-version-num') for m in ms]}")
        check("L8 q1 v1/v2 两个无摘要旧空壳单列为无法核对",
              sorted(unv) == [1, 2], f"unverifiable={unv}")

        st, html = verify_upload(base, "assets/logo.svg", logo_v1_bytes, "logo-v1.txt")
        ms = match_nums(html)
        unv = unverifiable_nums(html)
        check("L9 logo v1 旧空壳列为无法核对、不匹配",
              sorted(unv) == [1] and not any(m.get("data-version-num") == "1" for m in ms),
              f"unv={unv} matches={[m.get('data-version-num') for m in ms]}")

        st, _ = http_get(base + "/download/1")  # 旧卷 q1 v1 的 id 恰为 1
        check("L10 旧空壳按版下载仍为 410", st == 410, f"status={st}")

        st, html = http_get(base + "/")
        check("L11 桶首页正常渲染并带核对入口",
              st == 200 and 'name="object_key"' in html and "转发文件核对入口" in html)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        logf.close()

    print()
    if FAILURES:
        print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
        sys.exit(1)
    print("结果:全部通过")


if __name__ == "__main__":
    main()
