#!/usr/bin/env python3
"""端到端测试：起 django-orm-lsp(stdio)，对 tests/fixture 合成项目发
completion / hover / definition / 自定义方法请求并断言。

运行：python3 tests/e2e_lsp.py
"""
import json
import os
import subprocess
import sys

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(PKG, "tests", "fixture")
VIEWS = os.path.join(ROOT, "app1", "views.py")
MODELS = os.path.join(ROOT, "app1", "models.py")

env = dict(os.environ, PYTHONPATH=PKG)
p = subprocess.Popen(
    [sys.executable, "-m", "django_orm_lsp", "--root", ROOT, "--stdio"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    cwd=ROOT, env=env,
)

_failures = []


def send(obj):
    data = json.dumps(obj).encode()
    p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
    p.stdin.flush()


def read_msg():
    headers = {}
    while True:
        line = p.stdout.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        k, _, v = line.partition(b":")
        headers[k.lower()] = v.strip()
    n = int(headers[b"content-length"])
    return json.loads(p.stdout.read(n))


def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def request(i, method, params):
    send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})


def wait_id(i, deadline_msgs=200):
    for _ in range(deadline_msgs):
        m = read_msg()
        if m is None:
            sys.exit("server died")
        if m.get("id") == i:
            return m
    sys.exit(f"timeout waiting id={i}")


def check(name, ok, detail=""):
    tag = "OK  " if ok else "FAIL"
    print(f"{tag} {name}" + (f"  {detail}" if detail else ""))
    if not ok:
        _failures.append(name)


view_text = open(VIEWS, encoding="utf-8").read()
view_lines = view_text.splitlines()


def locate(snippet, offset=0):
    """返回 (line, character)：snippet 末尾（光标位置）。"""
    pos = view_text.index(snippet, offset) + len(snippet)
    line = view_text.count("\n", 0, pos)
    return line, pos - (view_text.rfind("\n", 0, pos) + 1)


def completion(i, snippet, offset=0):
    line, col = locate(snippet, offset)
    request(i, "textDocument/completion", {
        "textDocument": {"uri": "file://" + VIEWS},
        "position": {"line": line, "character": col},
    })
    result = wait_id(i).get("result") or {}
    return {item.get("label") for item in result.get("items", result if isinstance(result, list) else [])}


# ---- initialize ----
send({
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "processId": None,
        "rootUri": "file://" + ROOT,
        "workspaceFolders": [{"uri": "file://" + ROOT, "name": "fixture"}],
        "capabilities": {"textDocument": {
            "completion": {"completionItem": {"snippetSupport": False}},
            "hover": {}, "definition": {},
        }},
    },
})
caps = wait_id(1).get("result", {}).get("capabilities", {})
check("initialize caps", caps.get("completionProvider") is not None,
      json.dumps(caps, ensure_ascii=False)[:120])
notify("initialized", {})

# ---- 1) author.<cursor>：默认 _set / related_name / 正向字段 ----
labels = completion(2, "= Author.objects.get(pk=pk)\n    books = author.")
check("author. has book_set & coauthored",
      {"book_set", "coauthored"} <= labels, f"n={len(labels)} sample={sorted(labels)[:8]}")
check("author. has fields & pk",
      {"name", "profile", "pk"} <= labels, f"n={len(labels)}")

# ---- 2) author.book_set 定义跳转 ----
line, col = locate("author.book_set")
request(3, "textDocument/definition", {
    "textDocument": {"uri": "file://" + VIEWS},
    "position": {"line": line, "character": col},
})
d3 = wait_id(3).get("result")
ok3 = bool(d3) and "app1/models.py" in json.dumps(d3)
check("definition book_set -> app1/models.py", ok3, json.dumps(d3, ensure_ascii=False)[:200])

# ---- 3) hover book_set ----
request(4, "textDocument/hover", {
    "textDocument": {"uri": "file://" + VIEWS},
    "position": {"line": line, "character": col},
})
h4 = (wait_id(4).get("result") or {}).get("contents", {})
h4_text = h4.get("value", "") if isinstance(h4, dict) else str(h4)
check("hover book_set mentions ForeignKey",
      "ForeignKey" in h4_text and "Book" in h4_text, h4_text[:120])

# ---- 4) author__<cursor>：跨表步进 ----
labels = completion(5, "Book.objects.filter(author__")
check("author__ suggests Author fields",
      {"name", "profile", "pk"} <= labels, f"n={len(labels)} sample={sorted(labels)[:8]}")

# ---- 5) author__name__<cursor>：查询算子 ----
labels = completion(6, "Book.objects.filter(author__name__")
check("author__name__ has lookups",
      {"icontains", "exact"} <= labels, f"n={len(labels)} sample={sorted(labels)[:8]}")

# ---- 6) related_query_name：co__ 从 Author 反查 Book ----
labels = completion(7, "Author.objects.filter(co__")
check("co__ (related_query_name) suggests Book fields",
      {"title", "author"} <= labels, f"n={len(labels)} sample={sorted(labels)[:8]}")

# ---- 7) M2M 反向继续步进 ----
labels = completion(8, "Book.objects.filter(tags__books__")
check("tags__books__ steps into Book",
      {"title", "author"} <= labels, f"n={len(labels)} sample={sorted(labels)[:8]}")

# ---- 8) 插件控制器自定义方法 ----
request(9, "django-orm-lsp/status", None)
s9 = wait_id(9).get("result") or {}
check("custom status", s9.get("indexed") is True and s9.get("models", 0) >= 4,
      json.dumps(s9, ensure_ascii=False))

request(10, "django-orm-lsp/refresh", None)
s10 = wait_id(10).get("result") or {}
check("custom refresh re-indexes", s10.get("models") == s9.get("models"),
      json.dumps(s10, ensure_ascii=False))

p.kill()
err = p.stderr.read().decode(errors="replace").strip()
if err:
    print("--- stderr ---")
    print(err[-1500:])

print()
if _failures:
    print(f"FAILURES: {len(_failures)} -> {_failures}")
    sys.exit(1)
print("ALL E2E PASS")
