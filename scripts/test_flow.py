#!/usr/bin/env python3
"""端到端实测脚本(仅标准库):正常清理 / 预览后恢复 / 删除失败模拟。

用法: python3 scripts/test_flow.py [base_url]   默认 http://127.0.0.1:8000
"""
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def req(path, method="GET", data=None):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data, doseq=True).encode()
    r = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


def reset():
    st, _ = req("/admin/reset", "POST", {})
    assert st == 200, f"reset failed: {st}"


def preview():
    """返回 [(vid, object_name, version_num, size), ...]"""
    st, html = req("/cleanup/preview")
    assert st == 200
    items = re.findall(
        r'value="(\d+)"[^>]*>\s*(\S+) v(\d+) \(([\d-]+), (\d+) B\)', html)
    return [(int(v), n, int(num), int(s)) for v, n, num, _, s in items]


def execute(ids, fail_id=None):
    data = [("version_ids", str(i)) for i in ids]
    if fail_id is not None:
        data.append(("fail_version_id", str(fail_id)))
    st, html = req("/cleanup/execute", "POST", data)
    assert st == 200, f"execute failed: {st}"
    deleted = [int(x) for x in
               re.findall(r'<li class="deleted" data-vid="(\d+)"', html)]
    failed = [int(x) for x in
              re.findall(r'<li class="failed" data-vid="(\d+)"', html)]
    skipped = [int(x) for x in
               re.findall(r'<li class="skipped" data-vid="(\d+)"', html)]
    reclaimed = int(re.search(r'id="reclaimed-bytes">(\d+)<', html).group(1))
    markers = re.search(r'id="markers">([^<]*)<', html).group(1)
    return deleted, failed, skipped, reclaimed, markers


def object_id(name):
    st, html = req("/")
    m = re.search(r'href="/object/(\d+)">' + re.escape(name) + r"<", html)
    return int(m.group(1)) if m else None


def vid_of(items, name, num):
    for v, n, nv, _ in items:
        if n == name and nv == num:
            return v
    return None


def size_of(items, vid):
    for v, _, _, s in items:
        if v == vid:
            return s
    return 0


print("=" * 60)
print("测试 A:正常清理(预览 -> 执行 -> 删除标记回收)")
print("=" * 60)
reset()
items = preview()
names = sorted({n for _, n, _, _ in items})
check("A1 预览列出 6 个过期非当前版", len(items) == 6,
      f"实际 {len(items)} 个: {[(n, nv) for _, n, nv, _ in items]}")
check("A2 未过保留期的 data/fresh.txt v1 不在清单",
      all(n != "data/fresh.txt" for n in names))

todo_oid = object_id("notes/todo.txt")
st, html = req(f"/object/{todo_oid}")
check("A3 带删除标记的对象读取当前版显示已删除",
      st == 200 and "已删除" in html)

ids = [v for v, *_ in items]
total = sum(s for *_, s in items)
deleted, failed, skipped, reclaimed, markers = execute(ids)
check("A4 实际删除 6 个版本", sorted(deleted) == sorted(ids),
      f"deleted={deleted}")
check("A5 无失败、无跳过", not failed and not skipped,
      f"failed={failed} skipped={skipped}")
check("A6 回收大小等于清单合计", reclaimed == total,
      f"reclaimed={reclaimed} 清单合计={total}")
check("A7 历史正文清空后回收删除标记",
      "notes/todo.txt" in markers and "docs/spec.md" in markers,
      f"markers={markers}")

q1_v1 = vid_of(items, "reports/q1.txt", 1)
q1_v3 = object_id("reports/q1.txt")
st, _ = req(f"/download/{q1_v1}")
check("A8 已回收版本下载返回 410", st == 410, f"status={st}")
st, html = req("/")
m = re.search(r'href="/download/(\d+)">下载 v3</a></td>\s*</tr>\s*</table>\s*$',
              html)
st, body = req("/object/%d" % object_id("reports/q1.txt"))
cur_dl = re.search(r'href="/download/(\d+)">下载当前版', body)
st, body = req("/download/" + cur_dl.group(1))
check("A9 当前版正文不受影响可下载", st == 200 and "Q1 财报终版" in body,
      f"status={st}")
check("A10 正文与标记全清空的对象已移除", object_id("notes/todo.txt") is None)

print()
print("=" * 60)
print("测试 B:预览后恢复(撤销删除 -> 执行时跳过已恢复版本)")
print("=" * 60)
reset()
items = preview()
spec_oid = object_id("docs/spec.md")
spec_v1 = vid_of(items, "docs/spec.md", 1)
st, html = req(f"/object/{spec_oid}")
check("B1 恢复前 docs/spec.md 显示已删除", st == 200 and "已删除" in html)
st, html = req(f"/object/{spec_oid}/restore", "POST", {})
check("B2 撤销删除后恢复最近一版正文", "清理页需求 v1" in html)

todo_oid = object_id("notes/todo.txt")
st, html = req(f"/object/{todo_oid}/restore", "POST", {})
check("B3 notes/todo.txt 撤销删除恢复 v2 正文", "TODO v2" in html)

ids = [v for v, *_ in items]
todo_v2 = vid_of(items, "notes/todo.txt", 2)
deleted, failed, skipped, reclaimed, markers = execute(ids)
check("B4 已恢复为当前版的版本被跳过",
      spec_v1 in skipped and todo_v2 in skipped,
      f"skipped={skipped}")
check("B5 其余 4 个版本实际删除",
      len(deleted) == 4 and spec_v1 not in deleted and todo_v2 not in deleted,
      f"deleted={deleted}")
st, body = req(f"/download/{spec_v1}")
check("B6 恢复后的版本正文仍可下载", st == 200 and "清理页需求 v1" in body,
      f"status={st}")
check("B7 恢复过的对象不再回收删除标记",
      "docs/spec.md" not in markers and "notes/todo.txt" not in markers,
      f"markers={markers}")

print()
print("=" * 60)
print("测试 C:指定一个版本模拟删除失败")
print("=" * 60)
reset()
items = preview()
q1_v1 = vid_of(items, "reports/q1.txt", 1)
q1_v1_size = size_of(items, q1_v1)
total = sum(s for *_, s in items)
ids = [v for v, *_ in items]
deleted, failed, skipped, reclaimed, markers = execute(ids, fail_id=q1_v1)
check("C1 指定版本进入失败列表", failed == [q1_v1], f"failed={failed}")
check("C2 其余 5 个版本实际删除", len(deleted) == 5 and q1_v1 not in deleted,
      f"deleted={deleted}")
check("C3 回收大小不含失败版本", reclaimed == total - q1_v1_size,
      f"reclaimed={reclaimed} 应为 {total - q1_v1_size}")
st, body = req(f"/download/{q1_v1}")
check("C4 失败版本正文保留可下载", st == 200 and "Q1 财报草稿" in body,
      f"status={st}")
check("C5 删除标记仍被正常回收",
      "notes/todo.txt" in markers and "docs/spec.md" in markers,
      f"markers={markers}")

print()
if FAILURES:
    print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
    sys.exit(1)
print("结果:全部通过")
