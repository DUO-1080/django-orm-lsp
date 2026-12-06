#!/usr/bin/env python3
"""关系图单元测试：默认 _set、related_name、O2O/M2M 反向、related_name='+'、
字符串引用、裸名外部引用回退、property/方法返回推断、查询算子。

运行：python3 tests/test_graph.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, PKG)

from django_orm_lsp.collector import collect          # noqa: E402
from django_orm_lsp.graph import KIND_M2M, KIND_O2O   # noqa: E402
from django_orm_lsp.infer import Context              # noqa: E402

ROOT = os.path.join(HERE, "fixture")
failures = []


def check(name, ok, detail=""):
    print(("OK   " if ok else "FAIL ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        failures.append(name)


g = collect(ROOT)
check("collect: 4 models", len(g.models) == 4,
      f"got={sorted(g.models)}")
check("collect: no errors", not g.errors, str(g.errors[:3]))
check("collect: app labels", {"app1.Author", "app1.Book",
                              "app2.Profile", "app2.Tag"} == set(g.models),
      str(sorted(g.models)))

author = g.models["app1.Author"]
book = g.models["app1.Book"]
profile = g.models["app2.Profile"]
tag = g.models["app2.Tag"]

# ---- 默认反向访问器（FK 在 Book 上 -> Author 侧为 book_set）----
rel = g.reverse_by_name("app1.Author", "book_set")
check("default accessor book_set", rel is not None and rel.query_name == "book")
check("  book_set source field", rel is not None
      and rel.source_model == "app1.Book" and rel.source_field == "author")
check("  book_set def location", rel is not None
      and rel.file.endswith("app1/models.py") and rel.line > 0)

# ---- 显式 related_name + related_query_name ----
rel = g.reverse_by_name("app1.Author", "coauthored")
check("related_name coauthored", rel is not None and rel.query_name == "co")
rel2 = g.reverse_by_name("app1.Author", "co")
check("related_query_name 'co'", rel2 is not None and rel2 is rel)

# ---- related_name='+' 禁用反向 ----
check("related_name='+' disabled",
      g.reverse_by_name("app1.Author", "secret_set") is None
      and g.reverse_by_name("app1.Author", "secret") is None)

# ---- OneToOneField 反向（related_name=owner）----
rel = g.reverse_by_name("app2.Profile", "owner")
check("o2o reverse accessor owner",
      rel is not None and rel.kind == KIND_O2O and rel.source_model == "app1.Author")

# ---- ManyToManyField 反向 ----
rel = g.reverse_by_name("app2.Tag", "books")
check("m2m reverse books",
      rel is not None and rel.kind == KIND_M2M and rel.source_model == "app1.Book")

# ---- 字符串引用 'app2.Profile' 解析 ----
f = author.fields["profile"]
check("string ref 'app2.Profile'", f.target == "app2.Profile", str(f.target))
f = book.fields["tags"]
check("string ref 'app2.Tag'", f.target == "app2.Tag", str(f.target))

# ---- property / 方法返回推断 ----
check("property author_profile -> Author",
      book.properties["author_profile"].target == "app1.Author",
      str(book.properties["author_profile"].target))
check("method related_author -> Author",
      book.methods["related_author"].target == "app1.Author",
      str(book.methods["related_author"].target))

# ---- 日期字段查询算子 ----
names = g.lookup_names(book.fields["published"])
check("DateTimeField lookups", "year" in names and "exact" in names)
check("CharField lookups", "exact" in g.lookup_names(book.fields["title"])
      and "year" not in g.lookup_names(book.fields["title"]))

# ---- 反向关系可补全（Author 上的全部访问器）----
accs = {r.accessor for r in g.reverses("app1.Author")}
check("Author reverse accessors", {"book_set", "coauthored"} <= accs, str(accs))

# ---- infer：fixture 文本上的链式推断 ----
text = open(os.path.join(ROOT, "app1", "models.py"), encoding="utf-8").read()
lines = text.splitlines()
use = next(i for i, ln in enumerate(lines) if "author_profile" in ln and "def" in ln)
ctx = Context(g, text, use, os.path.join(ROOT, "app1", "models.py"))
check("infer bare Author", ctx.infer("Author") == "app1.Author")
check("infer Author.objects.filter()", ctx.infer("Author.objects.filter(id=1)")
      == "app1.Author")
check("infer Author.objects.first().book_set",
      ctx.infer("Author.objects.first().book_set") == "app1.Book")
check("infer unknown", ctx.infer("nothing") is None)

# ---- 双下划线路径步进（server.step_component）----
from django_orm_lsp.server import step_component, suggestions_from_state  # noqa: E402

state = ("app1.Book", None, False)
state = step_component(g, state, "author")           # Book.author -> Author
check("__ step author", state is not None and state[0] == "app1.Author")
state = step_component(g, state, "profile")          # Author.profile -> Profile
check("__ step profile", state is not None and state[0] == "app2.Profile")
state = step_component(g, state, "owner")            # Profile.owner (o2o 反向) -> Author
check("__ step o2o reverse owner", state is not None and state[0] == "app1.Author")
labels = {it["label"] for it in suggestions_from_state(g, state)}
check("__ suggestions after reverse", {"book_set", "coauthored", "name"} <= labels,
      str(sorted(labels)[:8]))

# 无效路径
bad = step_component(g, ("app1.Book", None, False), "nope")
check("__ invalid component -> None", bad is None)

print()
if failures:
    print(f"FAILURES: {len(failures)} -> {failures}")
    sys.exit(1)
print("ALL GRAPH TESTS PASS")
