"""静态 AST 采集器：扫描项目 models.py，抽取模型/字段/关系（不运行 Django）。"""
from __future__ import annotations

import ast
import os
import warnings
from typing import Dict, Iterator, List, Optional, Tuple

from .graph import (
    KIND_FK,
    KIND_M2M,
    KIND_O2O,
    FieldDef,
    ModelGraph,
    ModelNode,
    PropDef,
)

REL_FIELDS: Dict[str, str] = {
    "ForeignKey": KIND_FK,
    "OneToOneField": KIND_O2O,
    "ManyToManyField": KIND_M2M,
}

SKIP_DIRS = {
    "migrations", "__pycache__", "venv", ".venv", "env", ".env",
    "node_modules", ".git", ".tox", "dist", "build", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".openidea", ".opencode", ".idea",
    ".cache", ".eggs", "site-packages",
}


def find_model_files(root: str) -> Iterator[str]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")
        )
        if "models.py" in filenames:
            yield os.path.join(dirpath, "models.py")
        if os.path.basename(dirpath) == "models" and "__init__.py" in filenames:
            for fn in sorted(filenames):
                if fn.endswith(".py"):
                    yield os.path.join(dirpath, fn)


def app_label_for(path: str, root: str) -> str:
    rel = os.path.relpath(path, root)
    parts = rel.split(os.sep)
    if "models" in parts:
        idx = parts.index("models")
        app = parts[idx - 1] if idx >= 1 else ""
    else:
        # <app>/models.py
        app = parts[-2] if len(parts) >= 2 else ""
    return app or os.path.basename(os.path.abspath(root))


def _ref_text(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: List[str] = []
        cur = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_model_class(node: ast.ClassDef, seen_names: set) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Attribute) and base.attr == "Model":
            return True
        if isinstance(base, ast.Name):
            if base.id == "Model" or base.id in seen_names:
                return True
        if isinstance(base, ast.Constant) and isinstance(base.value, str):
            if base.value in ("Model", "models.Model") or base.value.endswith(".Model"):
                return True
    return False


def _meta_app_label(node: ast.ClassDef) -> Optional[str]:
    for child in node.body:
        if isinstance(child, ast.ClassDef) and child.name == "Meta":
            for stmt in child.body:
                if isinstance(stmt, ast.Assign):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name) and t.id == "app_label":
                            return _const_str(stmt.value)
                elif isinstance(stmt, ast.AnnAssign):
                    if isinstance(stmt.target, ast.Name) and stmt.target.id == "app_label":
                        return _const_str(stmt.value)
    return None


def _name_pos(stmt: ast.AST) -> Tuple[int, int]:
    """字段名的 0-based (line, col)。"""
    target = stmt
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        target = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
    lineno = getattr(target, "lineno", getattr(stmt, "lineno", 1))
    col = getattr(target, "col_offset", getattr(stmt, "col_offset", 0))
    return lineno - 1, col


def _is_property(fn: ast.FunctionDef) -> bool:
    for d in fn.decorator_list:
        if isinstance(d, ast.Name) and d.id == "property":
            return True
        if isinstance(d, ast.Attribute) and d.attr == "property":
            return True
    return False


def _expr_root_ref(node: ast.AST) -> Optional[str]:
    """表达式最左名字：`DevicePrototype.objects.get(...)` -> `DevicePrototype`。"""
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.IfExp):
            return _expr_root_ref(node.body) or _expr_root_ref(node.orelse)
        elif isinstance(node, ast.Name):
            return node.id
        else:
            return None


def _return_refs(fn: ast.FunctionDef) -> List[str]:
    refs: List[str] = []
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Return) and sub.value is not None:
            ref = _expr_root_ref(sub.value)
            if ref and ref not in ("None", "True", "False"):
                refs.append(ref)
    return refs


def _bare_self(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "self"


def _self_rooted(node: ast.AST) -> bool:
    """`self` / `self.x` / `self.f()` 这类以 self 为根的表达式。"""
    return _bare_self(_root_name(node))


def _method_return_refs(fn: ast.FunctionDef) -> List[str]:
    """方法返回推断：`return result` 结合局部赋值 `result = X.objects...` -> X。

    只接受能指向模型的名字；`self.x` 这类属性访问不冒充模型（宁缺毋滥）。
    """
    local: Dict[str, List[str]] = {}
    for sub in ast.walk(fn):
        if not isinstance(sub, (ast.Assign, ast.AnnAssign)):
            continue
        targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        if sub.value is None:
            continue
        ref = None
        if _bare_self(sub.value):
            ref = "self"
        elif not _self_rooted(sub.value):
            ref = _expr_root_ref(sub.value)
        if ref and ref not in ("None", "True", "False"):
            local.setdefault(targets[0].id, []).append(ref)

    refs: List[str] = []
    for sub in ast.walk(fn):
        if not isinstance(sub, ast.Return) or sub.value is None:
            continue
        v = sub.value
        if isinstance(v, ast.Name) and v.id in local:
            refs.extend(local[v.id])
        elif _bare_self(v):
            refs.append("self")
        elif not _self_rooted(v):
            ref = _expr_root_ref(v)
            if ref and ref not in ("None", "True", "False"):
                refs.append(ref)

    out: List[str] = []
    seen = set()
    for r in refs:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _root_name(node: ast.AST) -> Optional[ast.AST]:
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        else:
            return node


def _extract_field(stmt: ast.AST, file: str) -> Optional[FieldDef]:
    if isinstance(stmt, ast.Assign):
        if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            return None
        name = stmt.targets[0].id
        value = stmt.value
    elif isinstance(stmt, ast.AnnAssign):
        if not isinstance(stmt.target, ast.Name) or stmt.value is None:
            return None
        name = stmt.target.id
        value = stmt.value
    else:
        return None

    if not isinstance(value, ast.Call):
        return None
    func = value.func
    if isinstance(func, ast.Attribute):
        fclass = func.attr
    elif isinstance(func, ast.Name):
        fclass = func.id
    else:
        return None

    kind: Optional[str] = REL_FIELDS.get(fclass)
    if kind is None:
        if fclass.endswith("Field"):
            kind = "scalar"
        else:
            return None  # objects = XxxManager() / GenericForeignKey 等

    line, col = _name_pos(stmt)

    target_ref: Optional[str] = None
    related_name: Optional[str] = None
    related_query_name: Optional[str] = None
    null = False
    primary_key = False

    if value.args:
        target_ref = _ref_text(value.args[0])
    for kw in value.keywords:
        if kw.arg == "to":
            target_ref = target_ref or _ref_text(kw.value)
        elif kw.arg == "related_name":
            related_name = _const_str(kw.value)
        elif kw.arg == "related_query_name":
            related_query_name = _const_str(kw.value)
        elif kw.arg == "null":
            null = isinstance(kw.value, ast.Constant) and kw.value.value is True
        elif kw.arg == "primary_key":
            primary_key = isinstance(kw.value, ast.Constant) and kw.value.value is True
        elif kw.arg == "kwargs" and kind != "scalar":
            # models.ForeignKey(*args, **kwargs) 动态构造：无法静态解析
            pass

    return FieldDef(
        name=name,
        kind=kind,
        field_class=fclass,
        file=file,
        line=line,
        col=col,
        target_ref=target_ref if kind != "scalar" else None,
        related_name=related_name,
        related_query_name=related_query_name,
        null=null,
        primary_key=primary_key,
    )


def collect(root: str) -> ModelGraph:
    graph = ModelGraph()
    root = os.path.abspath(root)

    for path in sorted(find_model_files(root)):
        try:
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            # 项目源码里的非法转义（如 "\{"）会触发 SyntaxWarning，压掉避免污染 stderr
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(src, filename=path)
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            graph.errors.append(f"parse failed: {path}: {exc}")
            continue

        app = app_label_for(path, root)
        seen_names: set = set()

        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            if not _is_model_class(node, seen_names):
                continue
            seen_names.add(node.name)

            model_app = _meta_app_label(node) or app
            key = f"{model_app}.{node.name}"
            mn = ModelNode(
                key=key,
                name=node.name,
                app=model_app,
                file=path,
                line=node.lineno - 1,
            )
            src_lines = src.splitlines()
            for stmt in node.body:
                fd = _extract_field(stmt, path)
                if fd is not None:
                    mn.add_field(fd)
                    continue
                if isinstance(stmt, ast.FunctionDef) and _is_property(stmt):
                    refs = _return_refs(stmt)
                    if refs:
                        sl = (src_lines[stmt.lineno - 1]
                              if stmt.lineno - 1 < len(src_lines) else "")
                        col = sl.find(stmt.name, stmt.col_offset)
                        if col < 0:
                            col = stmt.col_offset
                        mn.properties[stmt.name] = PropDef(
                            name=stmt.name, file=path,
                            line=stmt.lineno - 1, col=col,
                            target_ref=refs[0],
                        )
                    continue
                if isinstance(stmt, ast.FunctionDef):
                    refs = _method_return_refs(stmt)
                    if refs:
                        sl = (src_lines[stmt.lineno - 1]
                              if stmt.lineno - 1 < len(src_lines) else "")
                        col = sl.find(stmt.name, stmt.col_offset)
                        if col < 0:
                            col = stmt.col_offset
                        mn.methods.setdefault(stmt.name, PropDef(
                            name=stmt.name, file=path,
                            line=stmt.lineno - 1, col=col,
                            target_ref=refs[0],
                        ))
                    continue
                if (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                    and stmt.value.func.id.endswith("Manager")
                ):
                    # objects = DeviceManager()：登记管理器类 -> 模型
                    graph.managers.setdefault(stmt.value.func.id, key)
            graph.add_model(mn)

    graph.finalize()
    return graph
