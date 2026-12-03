#!/usr/bin/env python3
"""版本核对 + 摘要留存失败 的端到端实测脚本(仅标准库,打真实 HTTP)。

用法: python3 scripts/test_verify.py [base_url]   默认 http://127.0.0.1:8000

覆盖:
- D 清理前:下载某版字节 -> 作为"转发文件"上传 /verify -> 按 SHA-256 命中唯一版,
  状态为正文可下载;当前版、不相关文件、字段别名、缺文件等边界;
- E 清理后同一文件:清理(新代码先留摘要再回收)后用清理前下载的同一字节再核对,
  回收版经留存摘要命中且标记不可下载(410);整个对象被移除的 notes/todo.txt、
  docs/spec.md 仍凭 version_digests 登记命中;当前版不受影响;
- G 摘要留存失败注入:指定版本 digest_fail_version_id,该版正文保留可下载、
  进入 digest-failed 列表、不计回收字节;其余版本摘要正常留存;
  并验证摘要失败版若属于带删除标记对象,其删除标记不会被回收。
"""
import hashlib
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


def req(path, method="GET", data=None):
    body = None
    headers = {}
    if data is not None:
        body = urllib.parse.urlencode(data, doseq=True).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    r = urllib.request.Request(BASE + path, data=body, method=method,
                               headers=headers)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def req_text(path, method="GET", data=None):
    st, raw = req(path, method, data)
    return st, raw.decode("utf-8", "replace")


def reset():
    st, _ = req("/admin/reset", "POST", {})
    assert st == 200, f"reset failed: {st}"


def preview():
    """返回 [(vid, object_name, version_num, size), ...]。"""
    st, html = req_text("/cleanup/preview")
    assert st == 200
    items = re.findall(
        r'value="(\d+)"[^>]*>\s*(\S+) v(\d+) \(([\d-]+), (\d+) B\)', html)
    return [(int(v), n, int(num), int(s)) for v, n, num, _, s in items]


def execute(ids, fail_id=None, digest_fail_id=None):
    data = [("version_ids", str(i)) for i in ids]
    if fail_id is not None:
        data.append(("fail_version_id", str(fail_id)))
    if digest_fail_id is not None:
        data.append(("digest_fail_version_id", str(digest_fail_id)))
    st, html = req_text("/cleanup/execute", "POST", data)
    assert st == 200, f"execute failed: {st}\n{html[:500]}"
    deleted = [int(x) for x in
               re.findall(r'<li class="deleted" data-vid="(\d+)"', html)]
    failed = [int(x) for x in
              re.findall(r'<li class="failed" data-vid="(\d+)"', html)]
    skipped = [int(x) for x in
               re.findall(r'<li class="skipped" data-vid="(\d+)"', html)]
    digest_failed = [int(x) for x in
                     re.findall(r'<li class="digest-failed" data-vid="(\d+)"', html)]
    reclaimed = int(re.search(r'id="reclaimed-bytes">(\d+)<', html).group(1))
    digests_retained = int(
        re.search(r'id="digests-retained">(\d+)<', html).group(1))
    markers = re.search(r'id="markers">([^<]*)<', html).group(1)
    return {"deleted": deleted, "failed": failed, "skipped": skipped,
            "digest_failed": digest_failed, "reclaimed": reclaimed,
            "digests_retained": digests_retained, "markers": markers,
            "html": html}


def download(vid):
    return req(f"/download/{vid}")


def object_id(name):
    _, html = req_text("/")
    m = re.search(r'href="/object/(\d+)">' + re.escape(name) + "<", html)
    return int(m.group(1)) if m else None


def current_vid(oid):
    _, html = req_text(f"/object/{oid}")
    m = re.search(r'href="/download/(\d+)">下载当前版', html)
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


def post_verify(object_key, payload, filename="forwarded-file.txt",
                key_field="object_key", file_field="file"):
    """以 multipart/form-data 提交核对表单(与浏览器选文件提交一致)。"""
    boundary = "----archivetest" + hashlib.sha1(os.urandom(16)).hexdigest()
    chunks = [
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="{key_field}"'.encode(),
        b"",
        object_key.encode("utf-8"),
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{filename}"'.encode(),
        b"Content-Type: application/octet-stream",
        b"",
        payload,
        f"--{boundary}--".encode(),
    ]
    body = b"\r\n".join(chunks)
    r = urllib.request.Request(
        BASE + "/verify", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def tag_attrs(tag_open):
    return dict(re.findall(r'([A-Za-z_:][\w:.-]*)="([^"]*)"', tag_open))


def parse_matches(html):
    out = []
    for m in re.finditer(r'<li class="match"([^>]*)>', html, re.S):
        out.append(tag_attrs(m.group(1)))
    return out


def parse_unverifiable(html):
    return [int(x) for x in re.findall(
        r'<li class="unverifiable"[^>]*data-version-num="(\d+)"', html, re.S)]


def sha(b):
    return hashlib.sha256(b).hexdigest()


# ============================================================ D: 清理前核对
print("=" * 64)
print("测试 D:清理前 —— 按版下载字节作为转发文件,按 SHA-256 核对")
print("=" * 64)
reset()
items = preview()
q1_v1 = vid_of(items, "reports/q1.txt", 1)
st, q1_v1_bytes = download(q1_v1)
check("D1 q1 v1 按版下载 200 且字节非空", st == 200 and len(q1_v1_bytes) == 66,
      f"status={st} bytes={len(q1_v1_bytes)}")
q1_v1_sha = sha(q1_v1_bytes)

st, html = post_verify("reports/q1.txt", q1_v1_bytes, "q1-v1-forwarded.txt")
matches = parse_matches(html)
check("D2 核对请求 200", st == 200, f"status={st}")
check("D3 恰好命中 1 个匹配版且为 v1",
      len(matches) == 1 and matches[0].get("data-version-num") == "1",
      f"matches={[(m.get('data-version-num'), m.get('data-state'), m.get('data-downloadable')) for m in matches]}")
if matches:
    m = matches[0]
    check("D4 匹配 v1 状态=有正文且可下载",
          m.get("data-state") == "body" and m.get("data-downloadable") == "yes"
          and m.get("data-vid") == str(q1_v1),
          f"state={m.get('data-state')} dl={m.get('data-downloadable')} vid={m.get('data-vid')}")
    check("D5 结果页给出按版下载链接且上传摘要正确",
          f'href="/download/{q1_v1}"' in html and q1_v1_sha in html,
          f"sha={q1_v1_sha[:16]}")

q1_oid = object_id("reports/q1.txt")
q1_cur = current_vid(q1_oid)
st, q1_cur_bytes = download(q1_cur)
st, html = post_verify("reports/q1.txt", q1_cur_bytes, "q1-current.txt")
matches = parse_matches(html)
check("D6 当前版文件命中 v3 且可下载",
      st == 200 and len(matches) == 1
      and matches[0].get("data-version-num") == "3"
      and matches[0].get("data-downloadable") == "yes",
      f"cur_vid={q1_cur} matches={[m.get('data-version-num') for m in matches]}")

st, html = post_verify("reports/q1.txt", b"this file does not exist in bucket\n",
                       "unknown.txt")
check("D7 不相关文件零匹配并给出提示",
      st == 200 and parse_matches(html) == [] and "没有任何版本" in html,
      f"status={st}")

st, html = post_verify("reports/q1.txt", q1_v1_bytes, key_field="object_name")
matches = parse_matches(html)
check("D8 兼容 object_name 字段名",
      st == 200 and len(matches) == 1
      and matches[0].get("data-version-num") == "1", f"status={st}")

st, html = post_verify("", q1_v1_bytes)
check("D9 缺少对象键返回 400 与错误提示", st == 400 and "对象键" in html,
      f"status={st}")

st, _ = req("/verify", "POST", {})
check("D10 空 POST(无文件)返回 400", st == 400, f"status={st}")

st, html = req_text("/verify?key=reports%2Fq1.txt")
check("D11 GET /verify?key= 预填对象键",
      st == 200 and 'value="reports/q1.txt"' in html, f"status={st}")

# ============================================================ E: 清理后同一文件
print()
print("=" * 64)
print("测试 E:清理后 —— 同一文件凭留存摘要命中;对象移除后仍可查")
print("=" * 64)
reset()
items = preview()
total = sum(s for *_, s in items)
ids = [v for v, *_ in items]
q1_v1 = vid_of(items, "reports/q1.txt", 1)
q1_v2 = vid_of(items, "reports/q1.txt", 2)
todo_v1 = vid_of(items, "notes/todo.txt", 1)
todo_v2 = vid_of(items, "notes/todo.txt", 2)
spec_v1 = vid_of(items, "docs/spec.md", 1)
# 清理前先把"转发文件"字节取好 —— 清理后用的是同一份字节。
_, same_q1_v1 = download(q1_v1)
_, same_q1_v2 = download(q1_v2)
_, same_todo_v1 = download(todo_v1)
_, same_todo_v2 = download(todo_v2)
_, same_spec_v1 = download(spec_v1)
q1_oid = object_id("reports/q1.txt")
q1_cur = current_vid(q1_oid)
_, same_q1_cur = download(q1_cur)

res = execute(ids)
check("E1 正常清理 6 版、无失败/跳过",
      sorted(res["deleted"]) == sorted(ids) and not res["failed"]
      and not res["skipped"] and not res["digest_failed"],
      f"deleted={res['deleted']} df={res['digest_failed']}")
check("E2 回收字节=清单合计且 6 版摘要留存成功",
      res["reclaimed"] == total and res["digests_retained"] == 6,
      f"reclaimed={res['reclaimed']} total={total} retained={res['digests_retained']}")

st, _ = download(q1_v1)
check("E3 回收版按版下载返回 410", st == 410, f"status={st}")

st, html = post_verify("reports/q1.txt", same_q1_v1, "same-q1-v1.txt")
matches = parse_matches(html)
check("E4 清理后同一 q1 v1 文件仍命中 v1",
      st == 200 and len(matches) == 1
      and matches[0].get("data-version-num") == "1",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")
if matches:
    m = matches[0]
    check("E5 命中的回收版标明不可下载、状态=digest、vid 仍在",
          m.get("data-downloadable") == "no" and m.get("data-state") == "digest"
          and m.get("data-vid") == str(q1_v1)
          and m.get("data-sha256") == sha(same_q1_v1),
          f"dl={m.get('data-downloadable')} state={m.get('data-state')}")
check("E6 q1 v2 同文件 likewise 经摘要命中且不可下载",
      (lambda h: (lambda ms: len(ms) == 1 and ms[0].get("data-version-num") == "2"
                  and ms[0].get("data-downloadable") == "no"
                  and ms[0].get("data-state") == "digest")(parse_matches(h)))(
          post_verify("reports/q1.txt", same_q1_v2)[1]))

check("E7 清理后 q1 键没有无法核对的空壳(摘要齐全)",
      parse_unverifiable(post_verify("reports/q1.txt", same_q1_cur)[1]) == [],
      f"unverifiable={parse_unverifiable(post_verify('reports/q1.txt', same_q1_cur)[1])}")

check("E8 notes/todo.txt 对象已整体移除(首页无链接)",
      object_id("notes/todo.txt") is None)
st, html = post_verify("notes/todo.txt", same_todo_v1, "same-todo-v1.txt")
matches = parse_matches(html)
check("E9 整体移除对象的 todo v1 仍凭摘要登记命中",
      st == 200 and len(matches) == 1
      and matches[0].get("data-version-num") == "1"
      and matches[0].get("data-state") == "archive"
      and matches[0].get("data-downloadable") == "no"
      and matches[0].get("data-vid") == "",
      f"matches={[(m.get('data-version-num'), m.get('data-state'), m.get('data-vid')) for m in matches]}")
check("E10 结果页明示摘要登记在案", "摘要登记在案" in html)

check("E11 docs/spec.md 对象已整体移除", object_id("docs/spec.md") is None)
st, html = post_verify("docs/spec.md", same_spec_v1, "same-spec-v1.txt")
matches = parse_matches(html)
check("E12 移除对象的 spec v1 仍命中(archive)",
      len(matches) == 1 and matches[0].get("data-version-num") == "1"
      and matches[0].get("data-state") == "archive",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")

st, html = post_verify("notes/todo.txt", same_todo_v2, "same-todo-v2.txt")
matches = parse_matches(html)
check("E13 todo v2(与 v1 不同字节)命中 v2 而非 v1",
      len(matches) == 1 and matches[0].get("data-version-num") == "2",
      f"matches={[m.get('data-version-num') for m in matches]}")

st, cur_bytes = download(q1_cur)
check("E14 当前版正文清理后仍可下载且内容不变",
      st == 200 and cur_bytes == same_q1_cur and "Q1 财报终版" in cur_bytes.decode(),
      f"status={st}")
st, html = post_verify("reports/q1.txt", cur_bytes, "q1-current-after.txt")
matches = parse_matches(html)
check("E15 当前版文件清理后仍命中 v3 且可下载",
      len(matches) == 1 and matches[0].get("data-version-num") == "3"
      and matches[0].get("data-downloadable") == "yes",
      f"matches={[m.get('data-version-num') for m in matches]}")

# ============================================================ G: 摘要留存失败
print()
print("=" * 64)
print("测试 G:摘要留存失败注入 —— 正文保留、统计跳过、其余照常留存")
print("=" * 64)
reset()
items = preview()
total = sum(s for *_, s in items)
ids = [v for v, *_ in items]
logo_v1 = vid_of(items, "assets/logo.svg", 1)
logo_size = size_of(items, logo_v1)
q1_v1 = vid_of(items, "reports/q1.txt", 1)
_, q1_v1_bytes = download(q1_v1)
_, logo_bytes = download(logo_v1)

res = execute(ids, digest_fail_id=logo_v1)
check("G1 摘要失败版进入 digest_failed 列表", res["digest_failed"] == [logo_v1],
      f"digest_failed={res['digest_failed']}")
check("G2 失败版不在实际删除列表,其余 5 版删除",
      logo_v1 not in res["deleted"] and len(res["deleted"]) == 5,
      f"deleted={res['deleted']}")
check("G3 无正文删除失败、无跳过", not res["failed"] and not res["skipped"],
      f"failed={res['failed']} skipped={res['skipped']}")
check("G4 回收字节不含摘要失败版",
      res["reclaimed"] == total - logo_size,
      f"reclaimed={res['reclaimed']} 期望={total - logo_size}")
check("G5 摘要留存成功计数为 5", res["digests_retained"] == 5,
      f"retained={res['digests_retained']}")
check("G6 结果页有摘要留存失败区块与原因",
      'id="digest-failed-count">1<' in res["html"]
      and "摘要留存失败" in res["html"]
      and "正文保留,不计入回收统计" in res["html"])

st, raw = download(logo_v1)
check("G7 摘要留存失败版正文保留、仍可按版下载",
      st == 200 and raw == logo_bytes and "logo v1 草稿" in raw.decode(),
      f"status={st}")
st, html = post_verify("assets/logo.svg", logo_bytes, "logo-v1.txt")
matches = parse_matches(html)
check("G8 保留的正文核对命中 v1 且可下载",
      st == 200 and len(matches) == 1
      and matches[0].get("data-version-num") == "1"
      and matches[0].get("data-state") == "body"
      and matches[0].get("data-downloadable") == "yes",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")
st, html = post_verify("reports/q1.txt", q1_v1_bytes, "q1-v1-after-g.txt")
matches = parse_matches(html)
check("G9 其余被清理版本摘要正常留存并可命中(不可下载)",
      len(matches) == 1 and matches[0].get("data-version-num") == "1"
      and matches[0].get("data-state") == "digest"
      and matches[0].get("data-downloadable") == "no",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")

print()
print("-- G2:摘要失败的是带删除标记对象的历史版 -> 该对象标记不得回收 --")
reset()
items = preview()
ids = [v for v, *_ in items]
todo_v1 = vid_of(items, "notes/todo.txt", 1)
todo_v2 = vid_of(items, "notes/todo.txt", 2)
_, todo_v1_bytes = download(todo_v1)
_, todo_v2_bytes = download(todo_v2)
res = execute(ids, digest_fail_id=todo_v1)
check("G10 todo v1 为唯一摘要失败版", res["digest_failed"] == [todo_v1],
      f"digest_failed={res['digest_failed']}")
check("G11 notes/todo.txt 标记因正文保留而不回收;docs/spec.md 标记照常回收",
      "notes/todo.txt" not in res["markers"] and "docs/spec.md" in res["markers"],
      f"markers={res['markers']}")
st, raw = download(todo_v1)
check("G12 todo v1 正文保留可下载且内容一致",
      st == 200 and raw == todo_v1_bytes and "TODO v1" in raw.decode(),
      f"status={st}")
st, html = post_verify("notes/todo.txt", todo_v1_bytes, "todo-v1.txt")
matches = parse_matches(html)
check("G13 todo v1 核对命中且可下载",
      len(matches) == 1 and matches[0].get("data-version-num") == "1"
      and matches[0].get("data-downloadable") == "yes",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")
st, html = post_verify("notes/todo.txt", todo_v2_bytes, "todo-v2.txt")
matches = parse_matches(html)
check("G14 todo v2 已回收但摘要留存 -> 命中 v2 不可下载",
      len(matches) == 1 and matches[0].get("data-version-num") == "2"
      and matches[0].get("data-state") == "digest"
      and matches[0].get("data-downloadable") == "no",
      f"matches={[(m.get('data-version-num'), m.get('data-state')) for m in matches]}")
todo_oid = object_id("notes/todo.txt")
st, html = req_text(f"/object/{todo_oid}")
check("G15 todo 对象仍在且当前版仍是删除标记(已删除页)",
      todo_oid is not None and st == 200 and "已删除" in html,
      f"oid={todo_oid}")

print()
if FAILURES:
    print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
    sys.exit(1)
print("结果:全部通过")
