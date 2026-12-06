"""极简表达式 → 模型推断。只认常见 ORM 模式，认不出一律返回 None（宁缺毋滥）。"""
from __future__ import annotations

import re
from typing import Dict, Optional

from .graph import KIND_FK, KIND_M2M, KIND_O2O, ModelGraph

# 链式调用后仍可当“模型/查询集”继续走属性
CHAIN_METHODS = {
    "filter", "exclude", "get", "get_or_create", "create", "first", "last",
    "latest", "earliest", "all", "none", "using", "order_by", "annotate",
    "distinct", "select_related", "prefetch_related", "only", "defer",
    "reverse", "iterator", "get_or_create",
}

_MANAGER_ATTRS = {"objects", "_default_manager", "_base_manager"}
_LEAD_KEYWORDS = re.compile(r"^(?:return|yield|await|not|and|or|if|elif|else|in|is)\s+")
_REL_KINDS = (KIND_FK, KIND_O2O, KIND_M2M)


def _match_open(s: str, close_idx: int) -> Optional[int]:
    depth = 0
    i = close_idx - 1
    while i >= 0:
        ch = s[i]
        if ch in ")]}":
            depth += 1
        elif ch in "([{":
            if depth == 0:
                return i
            depth -= 1
        i -= 1
    return None


class Context:
    """一份文档 + 光标位置上的推断上下文。"""

    def __init__(self, graph: ModelGraph, text: str, cursor_line: int, path: Optional[str] = None):
        self.graph = graph
        self.path = path
        self.lines = text.splitlines()
        if not self.lines:
            self.lines = [""]
        self.cursor_line = max(0, min(cursor_line, len(self.lines) - 1))
        self.class_name, self.is_manager = self._enclosing_class()
        self.current_model = self._resolve_current_model()
        self.annotations: Dict[str, str] = {}
        self.assignments: Dict[str, str] = {}
        self._scan()

    # ---------- 作用域信息 ----------

    def _enclosing_class(self):
        last = None
        for ln in self.lines[: self.cursor_line + 1]:
            m = re.match(r"^class\s+(\w+)", ln)
            if m:
                last = m.group(1)
        if last is None:
            return None, False
        if last in self.graph.managers:
            return last, True
        return last, False

    def _resolve_current_model(self) -> Optional[str]:
        if not self.class_name:
            return None
        key = self.graph.by_name(self.class_name, self.path)
        if key:
            return key
        return self.graph.managers.get(self.class_name)

    def _type_name(self, typ: str) -> Optional[str]:
        typ = typ.strip().split(".")[-1]
        return typ or None

    def _scan(self) -> None:
        # 1) def 参数注解（收集到光标为止的所有 def 头，允许跨行）
        for i, ln in enumerate(self.lines[: self.cursor_line + 1]):
            if not re.match(r"^\s*def\s", ln):
                continue
            chunk = ln
            j = i + 1
            while ")" not in chunk and j <= self.cursor_line:
                chunk += " " + self.lines[j]
                j += 1
            head = chunk.split("(", 1)[-1] if "(" in chunk else chunk
            for m in re.finditer(r"(\w+)\s*:\s*([A-Za-z_][\w.]*)", head):
                var, typ = m.group(1), m.group(2)
                if var in ("self", "cls"):
                    continue
                key = self._type_name(typ)
                if key and self.graph.by_name(key, self.path):
                    self.annotations[var] = self.graph.by_name(key, self.path)

        # 2) 光标所在作用域内的赋值 / for 变量
        start = self.cursor_line
        while start > 0 and not re.match(r"^\s*(def |class |@)", self.lines[start]):
            start -= 1
        for i in range(start, self.cursor_line + 1):
            ln = self.lines[i]
            m = re.match(r"^\s*(\w+)\s*:\s*[\w.\[\], ]+\s*=(?!=)", ln)
            if m:
                self._assign(m.group(1), ln.split("=", 1)[1])
                continue
            m = re.match(r"^\s*(\w+)\s*=(?!=)", ln)
            if m:
                self._assign(m.group(1), ln[m.end():])
                continue
            m = re.match(r"^\s*for\s+(\w+)\s+in\s+(.+?)\s*:", ln)
            if m:
                var, rhs = m.group(1), m.group(2).strip()
                if re.match(r"^(?:enumerate|zip|sorted|reversed|iter)\s*\(", rhs):
                    continue
                key = self.infer(rhs)
                if key:
                    self.assignments[var] = key

    def _assign(self, var: str, rhs: str) -> None:
        key = self.infer(rhs)
        if key:
            self.assignments[var] = key

    # ---------- 表达式推断 ----------

    def infer(self, s: Optional[str]) -> Optional[str]:
        if s is None:
            return None
        s = s.strip()
        if not s or s.startswith("#"):
            return None
        if "#" in s:
            s = s.split("#", 1)[0].strip()
            if not s:
                return None
        while True:
            m = _LEAD_KEYWORDS.match(s)
            if not m:
                break
            s = s[m.end():].strip()
        s = self._strip_parens(s)
        if not s:
            return None

        if s.endswith(")"):
            oi = _match_open(s, len(s) - 1)
            if oi is None:
                return None
            head = s[:oi].rstrip()
            if not head:
                return None
            if head.endswith(")"):
                # 嵌套调用 `A.b(x).first()`：head 整体仍是表达式，剥一层再推
                return self.infer(head)
            if "." in head:
                dot = head.rfind(".")
                meth = head[dot + 1:].strip()
                recv = head[:dot]
                if meth in CHAIN_METHODS:
                    return self.infer(recv)
                # 模型方法返回推断：`group.device_prototype()` -> DevicePrototype
                rkey = self.infer(recv)
                if rkey:
                    node = self.graph.model(rkey)
                    if node is not None:
                        mdef = node.methods.get(meth)
                        if mdef is not None and mdef.target:
                            return mdef.target
                return None
            return self._base_model(head)

        if s.endswith("]"):
            oi = _match_open(s, len(s) - 1)
            if oi is None:
                return None
            return self.infer(s[:oi].rstrip())

        return self._walk_chain(s)

    @staticmethod
    def _strip_parens(s: str) -> str:
        while s.startswith("(") and s.endswith(")"):
            oi = _match_open(s, len(s) - 1)
            if oi != 0:
                break
            s = s[1:-1].strip()
        return s

    def _base_model(self, name: str) -> Optional[str]:
        if name in ("self", "cls"):
            return self.current_model
        if name in self.annotations:
            return self.annotations[name]
        if name in self.assignments:
            return self.assignments[name]
        return self.graph.by_name(name, self.path)

    def _walk_chain(self, s: str) -> Optional[str]:
        parts = [p.strip() for p in s.split(".")]
        if any(not p for p in parts):
            return None
        key = self._base_model(parts[0])
        if key is None:
            return None
        for p in parts[1:]:
            if p.endswith(")"):
                # 链中的调用段：`X.first()` / `group.device_prototype()`
                oi = _match_open(p, len(p) - 1)
                if oi is None:
                    return None
                head = p[:oi].strip()
                if not head or "." in head:
                    return None
                if head in CHAIN_METHODS:
                    continue
                node = self.graph.model(key)
                if node is not None:
                    mdef = node.methods.get(head)
                    if mdef is not None and mdef.target:
                        key = mdef.target
                        continue
                return None
            key = self._walk_attr(key, p)
            if key is None:
                return None
        return key

    def _walk_attr(self, key: str, attr: str) -> Optional[str]:
        if attr in _MANAGER_ATTRS:
            return key
        node = self.graph.model(key)
        if node and attr in node.fields:
            f = node.fields[attr]
            if f.kind in _REL_KINDS and f.target:
                return f.target
            return None
        if node:
            prop = node.properties.get(attr)
            if prop is not None and prop.target:
                return prop.target
        rel = self.graph.reverse_by_name(key, attr)
        if rel:
            return rel.source_model
        return None
