"""stdio LSP 服务端：completion / hover / definition（纯标准库实现 LSP 帧协议）。"""
from __future__ import annotations

import json
import os
import re
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

from .collector import collect
from .graph import (
    KIND_FK,
    KIND_M2M,
    KIND_O2O,
    REL_KINDS,
    FieldDef,
    ModelGraph,
    ReverseRel,
)
from .infer import Context

ORM_CALLS = {
    "filter", "exclude", "get", "get_or_create", "values", "values_list",
    "order_by", "annotate", "prefetch_related", "select_related", "only",
    "defer", "latest", "earliest",
}

KIND_LABEL = {
    KIND_FK: "ForeignKey",
    KIND_O2O: "OneToOneField",
    KIND_M2M: "ManyToManyField",
}

# LSP CompletionItemKind
KIND_FIELD = 5
KIND_LOOKUP = 14
KIND_REVERSE = 18
KIND_METHOD = 2

PK_FIELD = FieldDef(name="pk", kind="scalar", field_class="AutoField")


# ---------------------------------------------------------------- 基础工具

def pos_to_offset(text: str, line: int, char: int) -> int:
    start = 0
    for _ in range(line):
        n = text.find("\n", start)
        if n == -1:
            return len(text)
        start = n + 1
    end = text.find("\n", start)
    if end == -1:
        end = len(text)
    return min(start + char, end)


def extract_receiver(text: str, dot_pos: int) -> str:
    """从点号位置向前扫描，取点号左侧的表达式（允许跨行续接）。"""
    i = dot_pos - 1
    depth = 0
    buf: List[str] = []
    while i >= 0:
        ch = text[i]
        if ch in ")]}":
            depth += 1
            buf.append(ch)
        elif ch in "([{":
            if depth == 0:
                break
            depth -= 1
            buf.append(ch)
        elif depth == 0:
            if ch == "\n":
                if buf:
                    break
            elif ch in ",=;#":
                break
            elif ch in " \t":
                if buf:
                    break
            else:
                buf.append(ch)
        i -= 1
    return "".join(reversed(buf)).strip()


def word_at(text: str, offset: int) -> Optional[Tuple[int, int]]:
    n = len(text)
    s = offset
    while s > 0 and (text[s - 1].isalnum() or text[s - 1] == "_"):
        s -= 1
    e = offset
    while e < n and (text[e].isalnum() or text[e] == "_"):
        e += 1
    if s == e:
        return None
    return s, e


def top_last_arg(seg: str) -> str:
    depth = 0
    start = 0
    for j, ch in enumerate(seg):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
        elif ch == "," and depth == 0:
            start = j + 1
    return seg[start:]


def _find_open_paren(text: str, i: int) -> Optional[int]:
    depth = 0
    while i >= 0:
        ch = text[i]
        if ch in ")]}":
            depth += 1
        elif ch in "([{":
            if depth == 0:
                return i
            depth -= 1
        i -= 1
    return None


def uri_to_path(uri: str) -> Optional[str]:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path) or None
    return uri


def path_to_uri(path: str) -> str:
    return "file://" + quote(path, safe="/")


# ---------------------------------------------------------------- 路径推导

def step_component(graph: ModelGraph, state, comp: str):
    """沿 `__` 路径走一步。state = (model_key, pending_field|None, terminal)。"""
    model, pending, terminal = state
    if terminal:
        return None
    if pending is None:
        if comp == "pk":
            return (model, PK_FIELD, False)
        node = graph.model(model)
        if node is None:
            return None
        if comp in node.fields:
            f = node.fields[comp]
            if f.kind in REL_KINDS and f.target:
                return (f.target, f, False)
            return (model, f, False)
        rel = graph.reverse_by_name(model, comp)
        if rel is not None:
            return (rel.source_model, None, False)
        return None
    # 停在字段上：关系字段可继续下钻（字段优先），否则按查询算子处理
    if pending.kind in REL_KINDS and pending.target:
        node = graph.model(model)
        if node is not None:
            if comp in node.fields:
                f = node.fields[comp]
                if f.kind in REL_KINDS and f.target:
                    return (f.target, f, False)
                return (model, f, False)
            rel = graph.reverse_by_name(model, comp)
            if rel is not None:
                return (rel.source_model, None, False)
    if comp in graph.lookup_names(pending):
        return (model, pending, True)
    return None


def suggestions_from_state(graph: ModelGraph, state) -> List[dict]:
    model, pending, terminal = state
    if terminal:
        return []
    items: List[dict] = []

    def add_fields(mkey: str) -> None:
        node = graph.model(mkey)
        if node:
            for fname in node.field_order:
                f = node.fields[fname]
                detail = f.field_class
                if f.kind in REL_KINDS and f.target:
                    detail += f" → {f.target}"
                items.append({
                    "label": fname,
                    "kind": KIND_FIELD,
                    "detail": detail,
                    "documentation": {"kind": "markdown",
                                      "value": f"`{f.file}:{f.line + 1}`"},
                })
        for rel in graph.reverses(mkey):
            items.append(reverse_item(rel))
        items.append({"label": "pk", "kind": KIND_FIELD, "detail": "主键"})

    if pending is None:
        add_fields(model)
        return items

    for name in graph.lookup_names(pending):
        items.append({
            "label": name,
            "kind": KIND_LOOKUP,
            "detail": f"lookup on {pending.name} ({pending.field_class})",
        })
    if pending.kind in REL_KINDS and pending.target:
        add_fields(model)
    return items


def reverse_item(rel: ReverseRel) -> dict:
    return {
        "label": rel.accessor,
        "kind": KIND_REVERSE,
        "detail": f"反向 {KIND_LABEL[rel.kind]} → {rel.source_model}.{rel.source_field}",
        "documentation": {"kind": "markdown",
                          "value": f"定义：`{rel.file}:{rel.line + 1}`"},
    }


# ---------------------------------------------------------------- 服务端

class LspServer:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.docs: Dict[str, str] = {}
        self.graph: Optional[ModelGraph] = None
        self._shutdown = False
        self.out = sys.stdout.buffer
        self._index()

    # ---------- IO ----------

    def _send(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.out.write(b"Content-Length: %d\r\n\r\n" % len(data))
        self.out.write(data)
        self.out.flush()

    def _reply(self, mid: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _error(self, mid: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": mid,
                    "error": {"code": code, "message": message}})

    def _log(self, msg: str) -> None:
        self._send({"jsonrpc": "2.0", "method": "window/logMessage",
                    "params": {"type": 3, "message": msg}})

    def run(self) -> None:
        stream = sys.stdin.buffer
        while True:
            msg = _read_message(stream)
            if msg is None:
                break
            self._dispatch(msg)

    # ---------- 索引 ----------

    def _index(self) -> None:
        try:
            g = collect(self.root)
            if g.models:
                self.graph = g
                self._log(
                    f"[django-orm-lsp] indexed {len(g.models)} models "
                    f"({len(g.errors)} errors, {len(g.external_refs)} external refs) "
                    f"from {self.root}"
                )
            else:
                self._log(f"[django-orm-lsp] no models under {self.root}; keeping previous index")
        except Exception:
            self._log("[django-orm-lsp] index failed:\n" + traceback.format_exc())

    def _stats(self) -> dict:
        """控制器（插件）查询用的索引摘要。"""
        g = self.graph
        if g is None:
            return {"root": self.root, "indexed": False,
                    "models": 0, "errors": 0, "managers": 0}
        return {"root": self.root, "indexed": True,
                "models": len(g.models), "errors": len(g.errors),
                "managers": len(g.managers)}

    # ---------- 分发 ----------

    def _dispatch(self, msg: dict) -> None:
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        try:
            if method == "initialize":
                self._on_initialize(mid, params)
            elif method == "shutdown":
                self._shutdown = True
                self._reply(mid, None)
            elif method == "exit":
                sys.exit(0 if self._shutdown else 1)
            elif method == "initialized":
                pass
            elif method == "textDocument/didOpen":
                td = params.get("textDocument", {})
                self.docs[td.get("uri", "")] = td.get("text", "")
            elif method == "textDocument/didChange":
                td = params.get("textDocument", {})
                changes = params.get("contentChanges") or []
                if changes:
                    self.docs[td.get("uri", "")] = changes[-1].get("text", "")
            elif method == "textDocument/didClose":
                self.docs.pop(params.get("textDocument", {}).get("uri", ""), None)
            elif method == "textDocument/didSave":
                td = params.get("textDocument", {})
                uri = td.get("uri", "")
                if "text" in td:
                    self.docs[uri] = td["text"]
                path = uri_to_path(uri)
                if path and (os.path.basename(path) == "models.py"
                             or os.sep + "models" + os.sep in path):
                    self._index()
            elif method == "workspace/didChangeWatchedFiles":
                for change in params.get("changes", []):
                    path = uri_to_path(change.get("uri", ""))
                    if path and (os.path.basename(path) == "models.py"
                                 or os.sep + "models" + os.sep in path):
                        self._index()
                        break
            elif method == "django-orm-lsp/status":
                self._reply(mid, self._stats())
            elif method == "django-orm-lsp/refresh":
                # 通知（无 id）或请求（有 id）都支持：重建索引后回报摘要。
                self._index()
                if mid is not None:
                    self._reply(mid, self._stats())
            elif method == "textDocument/completion":
                self._reply(mid, self.completion(params))
            elif method == "textDocument/hover":
                self._reply(mid, self.hover(params))
            elif method == "textDocument/definition":
                self._reply(mid, self.definition(params))
            elif method is not None and method.startswith("$/"):
                if mid is not None:
                    self._reply(mid, None)
            elif mid is not None:
                self._error(mid, -32601, f"method not found: {method}")
        except Exception:
            tb = traceback.format_exc()
            self._log(tb)
            if mid is not None:
                self._error(mid, -32603, tb)

    def _on_initialize(self, mid: Any, params: dict) -> None:
        root = None
        folders = params.get("workspaceFolders") or []
        if folders:
            root = uri_to_path(folders[0].get("uri", ""))
        if not root:
            root = uri_to_path(params.get("rootUri") or "")
        if not root:
            root = params.get("rootPath")
        if root and os.path.abspath(root) != self.root:
            self.root = os.path.abspath(root)
            self._index()
        self._reply(mid, {
            "capabilities": {
                "positionEncoding": "utf-16",
                "textDocumentSync": {
                    "openClose": True,
                    "change": 1,
                    "save": {"includeText": True},
                },
                "completionProvider": {
                    "triggerCharacters": [".", "_"],
                    "resolveProvider": False,
                },
                "hoverProvider": True,
                "definitionProvider": True,
            },
            "serverInfo": {"name": "django-orm-lsp", "version": "0.1.0"},
        })

    # ---------- 文档 ----------

    def _text(self, uri: str) -> Optional[str]:
        t = self.docs.get(uri)
        if t is not None:
            return t
        path = uri_to_path(uri)
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    return fh.read()
            except OSError:
                return None
        return None

    @staticmethod
    def _lookup_context(text: str, offset: int) -> Optional[dict]:
        i = offset - 1
        for _ in range(6):
            paren = _find_open_paren(text, i)
            if paren is None:
                return None
            before = text[:paren]
            m = re.search(r"\.([A-Za-z_][A-Za-z0-9_]*)\s*$", before)
            if m and m.group(1) in ORM_CALLS:
                return {
                    "open": paren,
                    "receiver": extract_receiver(text, m.start()),
                    "method": m.group(1),
                }
            if re.search(r"Q\s*$", before):
                i = paren - 1
                continue
            return None
        return None

    # ---------- completion ----------

    def completion(self, params: dict) -> dict:
        empty = {"isIncomplete": False, "items": []}
        if self.graph is None:
            return empty
        uri = params.get("textDocument", {}).get("uri", "")
        pos = params.get("position", {})
        line = pos.get("line", 0)
        char = pos.get("character", 0)
        text = self._text(uri)
        if text is None:
            return empty
        lines = text.splitlines()
        if line >= len(lines):
            return empty
        line_text = lines[line]
        prefix = line_text[:char] if char <= len(line_text) else line_text
        if prefix.lstrip().startswith("#"):
            return empty
        offset = pos_to_offset(text, line, char)
        ctx = Context(self.graph, text, line, uri_to_path(uri))

        # ---- B: 双下划线查询路径 ----
        lc = self._lookup_context(text, offset)
        if lc is not None:
            seg = text[lc["open"] + 1: offset]
            arg = top_last_arg(seg)
            if "=" not in arg:
                m = re.search(r"[A-Za-z0-9_]*$", arg)
                token = m.group(0)
                if not token or "__" in token:
                    start = ctx.infer(lc["receiver"])
                    if start:
                        pre = token
                        idx = pre.count("__")
                        comps = token.split("__")
                        state = (start, None, False)
                        ok = True
                        for c in comps[:idx]:
                            state = step_component(self.graph, state, c)
                            if state is None:
                                ok = False
                                break
                        if ok:
                            partial = pre.split("__")[-1]
                            raw = suggestions_from_state(self.graph, state)
                            if partial:
                                raw = [it for it in raw
                                       if it["label"].startswith(partial)]
                            return {"isIncomplete": False, "items": raw}

        # ---- A: 点号补全 ----
        dot_in_line = prefix.rfind(".")
        if dot_in_line == -1:
            return empty
        partial = prefix[dot_in_line + 1:]
        if partial and not re.fullmatch(r"[A-Za-z0-9_]*", partial):
            return empty
        dot_abs = offset - (char - dot_in_line)
        receiver = extract_receiver(text, dot_abs)
        if not receiver:
            return empty
        if re.fullmatch(r"self|cls", receiver) and ctx.is_manager:
            return empty
        model = ctx.infer(receiver)
        if not model:
            return empty
        items = self._model_items(model, partial)
        return {"isIncomplete": False, "items": items}

    def _model_items(self, model: str, partial: str = "") -> List[dict]:
        g = self.graph
        assert g is not None
        items: List[dict] = []
        node = g.model(model)
        if node:
            for fname in node.field_order:
                if partial and not fname.startswith(partial):
                    continue
                f = node.fields[fname]
                detail = f.field_class
                if f.kind in REL_KINDS and f.target:
                    detail += f" → {f.target}"
                items.append({
                    "label": fname,
                    "kind": KIND_FIELD,
                    "detail": detail,
                    "documentation": {"kind": "markdown",
                                      "value": f"`{f.file}:{f.line + 1}`"},
                })
        for rel in g.reverses(model):
            if partial and not rel.accessor.startswith(partial):
                continue
            items.append(reverse_item(rel))
        if node:
            for mname in sorted(node.methods):
                if partial and not mname.startswith(partial):
                    continue
                mdef = node.methods[mname]
                detail = "方法"
                if mdef.target:
                    detail += f" → {mdef.target}"
                items.append({
                    "label": mname,
                    "kind": KIND_METHOD,
                    "detail": detail,
                    "documentation": {"kind": "markdown",
                                      "value": f"`{mdef.file}:{mdef.line + 1}`"},
                })
        if not partial or "pk".startswith(partial):
            items.append({"label": "pk", "kind": KIND_FIELD, "detail": "主键"})
        return items

    # ---------- hover / definition ----------

    def _point(self, params: dict):
        """返回 (kind, payload, ws, we)；kind ∈ field|reverse|lookup。"""
        if self.graph is None:
            return None
        uri = params.get("textDocument", {}).get("uri", "")
        pos = params.get("position", {})
        line = pos.get("line", 0)
        char = pos.get("character", 0)
        text = self._text(uri)
        if text is None:
            return None
        offset = pos_to_offset(text, line, char)
        ctx = Context(self.graph, text, line, uri_to_path(uri))
        w = word_at(text, offset)
        if w is None:
            return None
        ws, we = w
        token = text[ws:we]

        # 1) 点号上下文：receiver.field / receiver.reverse
        before = text[:ws].rstrip()
        if before.endswith("."):
            dot_abs = text[:ws].rfind(".")
            recv = extract_receiver(text, dot_abs)
            model = ctx.infer(recv)
            if not model:
                return None
            node = self.graph.model(model)
            if node and token in node.fields:
                return ("field", node.fields[token], ws, we)
            if node and token in node.properties:
                return ("property", node.properties[token], ws, we)
            if node and token in node.methods:
                return ("method", node.methods[token], ws, we)
            rel = self.graph.reverse_by_name(model, token)
            if rel is not None:
                return ("reverse", rel, ws, we)
            return None

        # 2) __ 路径上下文
        lc = self._lookup_context(text, offset)
        if lc is None:
            return None
        seg = text[lc["open"] + 1: offset]
        arg = top_last_arg(seg)
        if "=" in arg:
            return None
        m = re.search(r"[A-Za-z0-9_]*$", arg)
        token2 = m.group(0)
        if not token2:
            return None
        token_start = offset - len(token2)
        idx = token2.count("__")
        comps = token2.split("__")
        start = ctx.infer(lc["receiver"])
        if not start:
            return None
        state: Any = (start, None, False)
        for c in comps[:idx]:
            state = step_component(self.graph, state, c)
            if state is None:
                return None
        if idx >= len(comps):
            return None
        comp = comps[idx]
        if not comp:
            return None
        # 成分在原文中的精确范围
        cstart = token_start + sum(len(comps[k]) + 2 for k in range(idx))
        cend = cstart + len(comp)

        model, pending, terminal = state
        if pending is None:
            if comp == "pk":
                return None
            node = self.graph.model(model)
            if node and comp in node.fields:
                return ("field", node.fields[comp], cstart, cend)
            rel = self.graph.reverse_by_name(model, comp)
            if rel is not None:
                return ("reverse", rel, cstart, cend)
            return None
        if pending.kind in REL_KINDS and pending.target:
            node = self.graph.model(model)
            if node and comp in node.fields:
                return ("field", node.fields[comp], cstart, cend)
            rel = self.graph.reverse_by_name(model, comp)
            if rel is not None:
                return ("reverse", rel, cstart, cend)
        if comp in self.graph.lookup_names(pending):
            return ("lookup", (comp, pending), cstart, cend)
        return None

    def hover(self, params: dict) -> Optional[dict]:
        pt = self._point(params)
        if pt is None:
            return None
        kind, payload, ws, we = pt
        uri = params.get("textDocument", {}).get("uri", "")
        text = self._text(uri) or ""
        line = text.count("\n", 0, ws)

        if kind == "field":
            f: FieldDef = payload
            lines = [f"**{f.name}** : `{f.field_class}`"]
            if f.kind in REL_KINDS and f.target:
                lines.append(f"- 关系：→ `{f.target}`")
            if f.related_name:
                lines.append(f"- related_name：`{f.related_name}`")
            lines.append(f"- 定义：`{f.file}:{f.line + 1}`")
            value = "\n".join(lines)
        elif kind == "property":
            p = payload
            lines = [f"**{p.name}** : `@property`"]
            if p.target:
                lines.append(f"- 返回模型：`{p.target}`")
            lines.append(f"- 定义：`{p.file}:{p.line + 1}`")
            value = "\n".join(lines)
        elif kind == "method":
            p = payload
            lines = [f"**{p.name}** : 方法"]
            if p.target:
                lines.append(f"- 返回模型：`{p.target}`")
            lines.append(f"- 定义：`{p.file}:{p.line + 1}`")
            value = "\n".join(lines)
        elif kind == "reverse":
            rel: ReverseRel = payload
            value = (
                f"**{rel.accessor}** — 反向 `{KIND_LABEL[rel.kind]}` 关系\n"
                f"- 关系：`{rel.source_model}.{rel.source_field}` → `{rel.target_model}`\n"
                f"- 查询名：`{rel.query_name}`\n"
                f"- 定义：`{rel.file}:{rel.line + 1}`"
            )
        else:
            name, f = payload
            value = (
                f"`{name}` — 查询算子\n"
                f"- 作用于 `{f.name}` (`{f.field_class}`)\n"
                f"- 定义：`{f.file}:{f.line + 1}`"
            )

        return {
            "contents": {"kind": "markdown", "value": value},
            "range": {
                "start": {"line": line, "character": ws - (text.rfind("\n", 0, ws) + 1)},
                "end": {"line": line, "character": we - (text.rfind("\n", 0, ws) + 1)},
            },
        }

    def definition(self, params: dict) -> Optional[List[dict]]:
        pt = self._point(params)
        if pt is None:
            return None
        kind, payload, ws, we = pt
        if kind == "field":
            f: FieldDef = payload
        elif kind in ("property", "method"):
            p = payload
            if not p.file:
                return None
            return [{
                "uri": path_to_uri(p.file),
                "range": {
                    "start": {"line": p.line, "character": p.col},
                    "end": {"line": p.line, "character": p.col + len(p.name)},
                },
            }]
        elif kind == "reverse":
            rel: ReverseRel = payload
            f = FieldDef(name=rel.source_field, kind="scalar",
                         field_class=KIND_LABEL[rel.kind],
                         file=rel.file, line=rel.line, col=rel.col)
        else:
            f = payload[1]
        if not f.file:
            return None
        return [{
            "uri": path_to_uri(f.file),
            "range": {
                "start": {"line": f.line, "character": f.col},
                "end": {"line": f.line, "character": f.col + len(f.name)},
            },
        }]


# ---------------------------------------------------------------- 帧协议

def _read_message(stream) -> Optional[dict]:
    headers: Dict[bytes, bytes] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
    try:
        n = int(headers.get(b"content-length", b"0"))
    except ValueError:
        return None
    if n <= 0:
        return None
    body = b""
    while len(body) < n:
        chunk = stream.read(n - len(body))
        if not chunk:
            return None
        body += chunk
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
            i += 2
        elif a == "--version":
            print("django-orm-lsp 0.1.0")
            return 0
        elif a == "--stdio":
            i += 1
        elif a in ("-h", "--help"):
            print("usage: python -m django_orm_lsp [--stdio] [--root PATH]")
            return 0
        else:
            i += 1
    root = root or os.environ.get("DJANGO_ORM_LSP_ROOT") or os.getcwd()
    server = LspServer(root)
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
