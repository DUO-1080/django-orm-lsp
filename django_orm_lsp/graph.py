"""模型关系图：模型节点、字段、反向关系、双下划线路径解析（纯标准库）。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

# 关系字段类别
KIND_FK = "fk"
KIND_O2O = "o2o"
KIND_M2M = "m2m"
REL_KINDS = (KIND_FK, KIND_O2O, KIND_M2M)

# 通用查询算子（可接在任意字段后）
LOOKUPS: Tuple[str, ...] = (
    "exact", "iexact", "in", "isnull", "gt", "gte", "lt", "lte",
    "contains", "icontains", "startswith", "istartswith", "endswith",
    "iendswith", "range", "regex", "iregex",
)
# 日期/时间字段专属算子
TEMPORAL_LOOKUPS: Tuple[str, ...] = (
    "year", "month", "day", "week_day", "hour", "minute", "second", "date", "time",
)


@dataclass
class FieldDef:
    name: str
    kind: str                 # "scalar" | "fk" | "o2o" | "m2m"
    field_class: str          # "CharField" / "ForeignKey" ...
    file: str = ""
    line: int = 0             # 0-based，指向字段名
    col: int = 0              # 0-based
    target: Optional[str] = None        # 关系字段解析后的模型 key "app.Model"
    target_ref: Optional[str] = None    # 源码里写的原始引用
    related_name: Optional[str] = None
    related_query_name: Optional[str] = None
    null: bool = False
    primary_key: bool = False


@dataclass
class PropDef:
    """`@property` 定义（如 Device.device_prototype），可解析到模型则用于链式推断。"""
    name: str
    file: str = ""
    line: int = 0
    col: int = 0
    target_ref: Optional[str] = None
    target: Optional[str] = None


@dataclass
class ReverseRel:
    accessor: str             # 实例属性：terminal_set / children / device
    query_name: str           # __ 查询名：terminal / children / device
    source_model: str         # 声明关系字段的模型 key
    source_field: str
    target_model: str
    kind: str                 # fk | o2o | m2m
    file: str = ""
    line: int = 0
    col: int = 0
    related_name: Optional[str] = None


@dataclass
class ModelNode:
    key: str                  # "app.Model"
    name: str
    app: str
    file: str
    line: int                 # 0-based，class 语句行
    fields: Dict[str, FieldDef] = field(default_factory=dict)
    field_order: List[str] = field(default_factory=list)
    properties: Dict[str, PropDef] = field(default_factory=dict)
    methods: Dict[str, PropDef] = field(default_factory=dict)

    def add_field(self, f: FieldDef) -> None:
        if f.name not in self.fields:
            self.field_order.append(f.name)
        self.fields[f.name] = f


class ModelGraph:
    def __init__(self) -> None:
        self.models: Dict[str, ModelNode] = {}
        self.errors: List[str] = []
        self.external_refs: List[str] = []     # 指向项目外模型（ContentType 等）
        self.managers: Dict[str, str] = {}     # 管理器类名 -> 模型 key
        self._lower_index: Dict[str, str] = {}
        self._name_index: Dict[str, List[str]] = {}
        self._reverse: Dict[str, List[ReverseRel]] = {}

    # ---------- 构建 ----------

    def add_model(self, node: ModelNode) -> None:
        if node.key in self.models:
            self.errors.append(f"duplicate model key: {node.key} ({node.file}:{node.line + 1})")
            return
        self.models[node.key] = node

    def resolve_ref(self, ref: str, owner_key: str) -> Optional[str]:
        ref = (ref or "").strip()
        if not ref:
            return None
        if ref == "self":
            return owner_key
        if "." in ref:
            key = ref
            if key in self.models:
                return key
            # Django 允许小写：'vdevice.vdcategory'
            return self._lower_index.get(key.lower())
        # 裸类名：优先同 app，其次全图唯一
        cands = self._name_index.get(ref, [])
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        owner_app = owner_key.split(".", 1)[0]
        same_app = [k for k in cands if k.split(".", 1)[0] == owner_app]
        if len(same_app) == 1:
            return same_app[0]
        return None

    def finalize(self) -> None:
        self._lower_index = {k.lower(): k for k in self.models}
        self._name_index = {}
        for k in self.models:
            self._name_index.setdefault(self.models[k].name, []).append(k)

        # 1) 解析关系字段的目标模型
        for m in self.models.values():
            for f in m.fields.values():
                if f.kind in REL_KINDS and f.target_ref:
                    f.target = self.resolve_ref(f.target_ref, m.key)
                    if f.target is None:
                        ref = f.target_ref or ""
                        if "." in ref:
                            self.errors.append(
                                f"unresolved target: {m.key}.{f.name} -> {ref!r}"
                            )
                        else:
                            # 裸名解析失败通常是项目外包（ContentType 等），不算错误
                            self.external_refs.append(f"{m.key}.{f.name} -> {ref!r}")

        # 1b) @property / 方法的返回根名字（return X.objects.get(...) -> X）
        for m in self.models.values():
            for p in list(m.properties.values()) + list(m.methods.values()):
                if p.target_ref and p.target is None:
                    p.target = self.resolve_ref(p.target_ref, m.key)
                    if p.target is None and "." in p.target_ref:
                        self.errors.append(
                            f"unresolved property: {m.key}.{p.name} -> {p.target_ref!r}"
                        )

        # 2) 反向关系索引
        self._reverse = {}
        for m in self.models.values():
            for f in m.fields.values():
                if f.kind not in REL_KINDS or not f.target:
                    continue
                if f.related_name == "+":      # related_name='+' 禁用反向
                    continue
                src = m.name.lower()
                if f.kind == KIND_O2O:
                    accessor = f.related_name or src
                else:
                    accessor = f.related_name or f"{src}_set"
                query = f.related_query_name or f.related_name or src
                rel = ReverseRel(
                    accessor=accessor,
                    query_name=query,
                    source_model=m.key,
                    source_field=f.name,
                    target_model=f.target,
                    kind=f.kind,
                    file=f.file,
                    line=f.line,
                    col=f.col,
                    related_name=f.related_name,
                )
                self._reverse.setdefault(f.target, []).append(rel)

    # ---------- 查询 ----------

    def model(self, key: str) -> Optional[ModelNode]:
        return self.models.get(key)

    def by_name(self, name: str, prefer_file: Optional[str] = None) -> Optional[str]:
        cands = self._name_index.get(name, [])
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        if prefer_file:
            same = [k for k in cands if self.models[k].file == prefer_file]
            if len(same) == 1:
                return same[0]
        return None

    def reverses(self, model_key: str) -> List[ReverseRel]:
        return list(self._reverse.get(model_key, []))

    def reverse_by_name(self, model_key: str, name: str) -> Optional[ReverseRel]:
        for rel in self._reverse.get(model_key, []):
            if rel.accessor == name or rel.query_name == name:
                return rel
        return None

    def lookup_names(self, field_def: Optional[FieldDef]) -> List[str]:
        names = list(LOOKUPS)
        if field_def is not None and field_def.field_class in (
            "DateTimeField", "DateField", "TimeField",
        ):
            names.extend(TEMPORAL_LOOKUPS)
        return names

    # ---------- 序列化（磁盘缓存可选） ----------

    def to_dict(self) -> dict:
        return {
            "models": {k: asdict(v) for k, v in self.models.items()},
            "errors": list(self.errors),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ModelGraph":
        g = cls()
        for k, d in data.get("models", {}).items():
            node = ModelNode(
                key=d["key"], name=d["name"], app=d["app"],
                file=d["file"], line=d["line"],
                field_order=list(d.get("field_order", [])),
            )
            for fname, fd in d.get("fields", {}).items():
                node.fields[fname] = FieldDef(**fd)
            for pname, pd in d.get("properties", {}).items():
                node.properties[pname] = PropDef(**pd)
            for mname, md in d.get("methods", {}).items():
                node.methods[mname] = PropDef(**md)
            g.models[k] = node
        g.errors = list(data.get("errors", []))
        g.finalize()
        return g
