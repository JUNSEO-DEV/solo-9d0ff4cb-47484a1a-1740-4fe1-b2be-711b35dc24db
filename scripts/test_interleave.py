#!/usr/bin/env python3
"""清理交错自测(确定性,进程内真实路由 + 真实 SQLite 文件)。

用 venv 解释器运行(需要 flask):
    /tmp/archive-venv/bin/python scripts/test_interleave.py

做法:
1. 临时 DB 启动真实 app;解析清理清单;
2. 在清理线程里执行 POST /cleanup/execute,并用 app 内的
   cleanup_before_commit_hook 在"6 版回收+摘要登记+标记回收全部写入完成、
   事务尚未提交"的精确点挂起;
3. 此刻并发发起多个 POST /verify(真实核对路由 + 显式只读快照事务):
   - 清理的写入尚未提交,核对必须读到同一份已提交的清理前数据
     (q1 v1 命中且 state=body / 可下载),不得出现跨提交的混合状态;
4. 放行清理提交,再核对同一文件:q1 v1 变为 state=digest / 不可下载(410),
   证明核对结果与提交状态严格对应。
"""
import io
import os
import re
import sys
import tempfile
import threading
import importlib.util

FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


def load_app(db_path):
    os.environ["DB_PATH"] = db_path
    os.environ["PORT"] = "8099"
    spec = importlib.util.spec_from_file_location(
        "archive_app_under_test", "/workspace/app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # 模块底部会 init_db()
    return mod


def preview_ids(client):
    resp = client.get("/cleanup/preview")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    items = re.findall(
        r'value="(\d+)"[^>]*>\s*(\S+) v(\d+) \(([\d-]+), (\d+) B\)', html)
    return [(int(v), n, int(num)) for v, n, num, _, _ in items]


def match_row(html, version_num):
    for m in re.finditer(r'<li class="match"([^>]*)>', html, re.S):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
        if attrs.get("data-version-num") == str(version_num):
            return attrs
    return None


def verify_q1v1(client, q1_bytes):
    resp = client.post(
        "/verify",
        data={"object_key": "reports/q1.txt",
              "file": (io.BytesIO(q1_bytes), "q1-v1-forwarded.txt")},
        content_type="multipart/form-data")
    return resp.status_code, resp.get_data(as_text=True)


def main():
    tmpdir = tempfile.mkdtemp(prefix="interleave-")
    db_path = os.path.join(tmpdir, "interleave.db")
    mod = load_app(db_path)
    app = mod.app

    setup = app.test_client()
    items = preview_ids(setup)
    ids = [v for v, _, _ in items]
    q1_v1_vid = next(v for v, n, num in items if n == "reports/q1.txt" and num == 1)
    # v3 是当前版,不在预览清单;用对象页解析当前版下载 vid(临时全新库)。
    idx = setup.get("/").get_data(as_text=True)
    oid_m = re.search(r'href="/object/(\d+)">reports/q1\.txt<', idx)
    q1_oid = int(oid_m.group(1))
    obj_html = setup.get(f"/object/{q1_oid}").get_data(as_text=True)
    q1_cur_vid = int(re.search(r'href="/download/(\d+)">下载当前版', obj_html).group(1))

    dl = setup.get(f"/download/{q1_v1_vid}")
    check("I0 清理前 q1 v1 可下载", dl.status_code == 200, f"vid={q1_v1_vid}")
    q1_v1_bytes = dl.data
    dl_cur = setup.get(f"/download/{q1_cur_vid}")
    q1_cur_bytes = dl_cur.data

    # ---- 安装提交前屏障钩子 ----
    ready = threading.Event()
    release = threading.Event()
    hook_error = []

    def barrier_hook():
        ready.set()
        if not release.wait(timeout=15):
            hook_error.append("barrier timeout")

    mod.cleanup_before_commit_hook = barrier_hook

    clean_client = app.test_client()
    cleanup_out = {}

    def run_cleanup():
        try:
            # dict 值为列表 -> Werkzeug 编码成重复的 version_ids 表单字段
            data = {"version_ids": [str(i) for i in ids]}
            r = clean_client.post("/cleanup/execute", data=data)
            cleanup_out["status"] = r.status_code
            cleanup_out["html"] = r.get_data(as_text=True)
        except Exception as exc:  # noqa: BLE001
            cleanup_out["error"] = repr(exc)

    t = threading.Thread(target=run_cleanup, name="cleanup-thread")
    t.start()
    check("I1 清理已到达提交前钩子", ready.wait(timeout=10),
          "cleanup hook did not fire")

    # ---- 清理事务未提交:并发核对必须一致地看到清理前快照 ----
    verify_results = []
    vthreads = []

    def concurrent_verify(idx_no):
        vc = app.test_client()
        try:
            st, html = verify_q1v1(vc, q1_v1_bytes)
            row = match_row(html, 1)
            audit_v1 = re.search(
                r'<tr class="audit-row"[^>]*data-version-num="1"[^>]*'
                r'data-state="([^"]+)"[^>]*data-downloadable="([^"]+)"',
                html, re.S)
            verify_results.append((idx_no, st, row,
                                   audit_v1.groups() if audit_v1 else None))
        except Exception as exc:  # noqa: BLE001
            verify_results.append((idx_no, -1, None, repr(exc)))

    for i in range(8):
        vt = threading.Thread(target=concurrent_verify, args=(i,),
                              name=f"verify-{i}")
        vthreads.append(vt)
        vt.start()
    for vt in vthreads:
        vt.join(timeout=15)

    check("I2 8 个并发核对全部 200",
          len(verify_results) == 8 and all(r[1] == 200 for r in verify_results),
          f"results={[(r[0], r[1]) for r in verify_results]}")
    coherent = all(
        row is not None and row.get("data-state") == "body"
        and row.get("data-downloadable") == "yes"
        for _, _, row, _ in verify_results)
    check("I3 交错窗口内所有核对都读到同一份清理前已提交快照(q1 v1=有正文/可下载)",
          coherent,
          f"rows={[(r[2].get('data-state') if r[2] else None, r[2].get('data-downloadable') if r[2] else None) for r in verify_results]}")
    audit_ok = all(isinstance(r[3], tuple) and r[3] == ("body", "yes")
                   for r in verify_results)
    check("I4 审计表行状态与匹配行一致(无跨提交混合)", audit_ok,
          f"audit={[r[3] for r in verify_results]}")

    # 清理仍被挂在提交前;确认此刻直接下载仍是旧正文(提交隔离)
    peek = app.test_client().get(f"/download/{q1_v1_vid}")
    check("I5 清理未提交时下载仍返回旧正文(读已提交数据)",
          peek.status_code == 200 and peek.data == q1_v1_bytes,
          f"status={peek.status_code}")

    # ---- 放行,等待清理提交 ----
    release.set()
    t.join(timeout=15)
    check("I6 清理线程正常结束且无钩子超时",
          not t.is_alive() and not hook_error and cleanup_out.get("status") == 200,
          f"alive={t.is_alive()} hook_err={hook_error} out={cleanup_out.get('status')} {cleanup_out.get('error','')}")

    post_client = app.test_client()
    st, html = verify_q1v1(post_client, q1_v1_bytes)
    row = match_row(html, 1)
    check("I7 清理提交后同一文件核对仍命中 v1,但状态=digest/不可下载",
          st == 200 and row is not None and row.get("data-state") == "digest"
          and row.get("data-downloadable") == "no"
          and row.get("data-vid") == str(q1_v1_vid),
          f"row={row}")
    dl = post_client.get(f"/download/{q1_v1_vid}")
    check("I8 清理提交后 q1 v1 下载返回 410", dl.status_code == 410,
          f"status={dl.status_code}")
    # 当前版 v3 不受影响
    r2 = post_client.post(
        "/verify",
        data={"object_key": "reports/q1.txt",
              "file": (io.BytesIO(q1_cur_bytes), "q1-v3.txt")},
        content_type="multipart/form-data")
    row3 = match_row(r2.get_data(as_text=True), 3)
    check("I9 当前版 v3 清理后仍命中且可下载",
          r2.status_code == 200 and row3 is not None
          and row3.get("data-state") == "body"
          and row3.get("data-downloadable") == "yes",
          f"row={row3}")

    # ---- 再做一次"清理与核对长时间交替"的轻量压力:连续 reset+清理+核对 ----
    # 验证快照事务在反复提交/重置下稳定。
    for round_no in range(3):
        rc = app.test_client()
        rc.post("/admin/reset", data={})
        items2 = preview_ids(rc)
        ids2 = [v for v, _, _ in items2]
        # 找到 q1 v1 字节(重置后 id 变化,从下载路由取)
        q1v1 = next(v for v, n, num in items2 if n == "reports/q1.txt" and num == 1)
        b = rc.get(f"/download/{q1v1}").data
        # 先核对(清理前)
        s1, h1 = verify_q1v1(rc, b)
        r_before = match_row(h1, 1)
        # 执行清理
        cr = rc.post("/cleanup/execute",
                     data={"version_ids": [str(i) for i in ids2]})
        assert cr.status_code == 200, cr.get_data(as_text=True)[:400]
        # 后核对(清理后)
        s2, h2 = verify_q1v1(rc, b)
        r_after = match_row(h2, 1)
        ok = (s1 == 200 and r_before and r_before.get("data-state") == "body"
              and s2 == 200 and r_after and r_after.get("data-state") == "digest")
        check(f"I10 交替轮次 {round_no + 1}:前 body/yes -> 后 digest/no", ok,
              f"before={r_before and r_before.get('data-state')} after={r_after and r_after.get('data-state')}")

    print()
    if FAILURES:
        print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
        sys.exit(1)
    print("结果:全部通过")


if __name__ == "__main__":
    main()
