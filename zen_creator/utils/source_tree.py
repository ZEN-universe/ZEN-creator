"""Trace the attributes of a package to the datasets and raw data they come from.

``source_tree`` follows an element and its attributes to the dataset collections,
datasets and raw data they are calculated from. The connections are read from the
code with the ``ast`` module and resolved against the imported modules, so no data
is loaded and nothing is downloaded. The result is a plain dictionary that a
documentation page can walk:

- an attribute uses the datasets and collections that its ``_set_<attribute>``
  setter, the helper methods it calls and the package functions it calls
  instantiate, together with the methods it calls on them and the conditions of
  the ``if`` statements around them;
- a collection method reads the keys of ``self.data`` that it, and the methods
  of the collection it calls, take with ``self.data["<key>"]`` or ``mark_used``;
- a collection takes its inputs from ``_get_data()``;
- a dataset is cited with its ``MetaData`` and reads the files of its
  ``_set_path()``.

Static analysis sees every branch, whatever the settings; the conditions are
shown with the connection. A key computed at run time cannot be resolved: the
method is then marked as possibly reading every input.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import logging
import pkgutil
import re
import subprocess
import textwrap
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar

from zen_creator.datasets import (
    AssumptionInformation,
    Dataset,
    DatasetCollection,
    SourceInformation,
)
from zen_creator.datasets.usage import _CachedProperty
from zen_creator.elements import Element
from zen_creator.sectors import Sector

# a dataset whose module matches this downloads its data instead of reading a file
DOWNLOAD_PATTERN = re.compile(r"\brequests\.|urlretrieve|urlopen|\bdownload", re.I)

logger = logging.getLogger(__name__)

T = TypeVar("T")
SourceClass = type[Dataset[Any]] | type[DatasetCollection]


# ---------- facts of a function ----------


@dataclass
class Facts:
    """What a function does with datasets, collections and its own class.

    Attributes:
        uses: Id of each dataset, collection or function used, with the methods
            called on it and the conditions under which it is used ("" when
            used unconditionally).
        self_refs: Names read from ``self``: methods, properties, attributes.
        keys: Keys of ``self.data`` read, with the methods called on them and
            the conditions under which they are read, as for ``uses``.
        dynamic_keys: Whether a key of ``self.data`` is computed at run time.
        information: "source" and "assumption" if the function creates a
            ``SourceInformation`` or ``AssumptionInformation``.
    """

    uses: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    self_refs: set[str] = field(default_factory=set)
    keys: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    dynamic_keys: bool = False
    information: set[str] = field(default_factory=set)

    def merge(self, other: Facts) -> None:
        for mine, theirs in ((self.uses, other.uses), (self.keys, other.keys)):
            for target, use in theirs.items():
                own = mine.setdefault(target, {"methods": set(), "conditions": set()})
                own["methods"] |= use["methods"]
                own["conditions"] |= use["conditions"]
        self.self_refs |= other.self_refs
        self.dynamic_keys |= other.dynamic_keys
        self.information |= other.information


def add_use(
    uses: dict[str, dict[str, set[str]]],
    target: str,
    method: str | None,
    condition: str,
) -> None:
    use = uses.setdefault(target, {"methods": set(), "conditions": set()})
    if method:
        use["methods"].add(method)
    use["conditions"].add(condition)


def use_entry(use: dict[str, set[str]]) -> dict[str, list[str]]:
    """A use as written to the page; a use without condition makes the other
    conditions irrelevant."""
    conditions = use["conditions"]
    return {
        "methods": sorted(use["methods"]),
        "conditions": [] if "" in conditions else sorted(conditions),
    }


def is_source_class(obj: Any) -> bool:
    """Whether obj is a concrete dataset or dataset collection class."""
    return (
        inspect.isclass(obj)
        and issubclass(obj, (Dataset, DatasetCollection))
        and obj not in (Dataset, DatasetCollection)
    )


# the objects behind the ids, to describe every object an id was given for
OBJECTS: dict[str, Any] = {}


def node_id(obj: Any) -> str:
    target = f"{obj.__module__}.{obj.__qualname__}"
    OBJECTS[target] = obj
    return target


def in_package(obj: Any, package: str) -> bool:
    return getattr(obj, "__module__", "").split(".")[0] == package


def is_self(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "self"


def is_self_attribute(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Attribute) and is_self(node.value) and node.attr == name


class FactVisitor(ast.NodeVisitor):
    """Collect the facts of one function, resolving names in its module."""

    def __init__(self, namespace: dict[str, Any], package: str):
        self.namespace = dict(namespace)
        self.package = package
        self.facts = Facts()
        self.conditions: list[str] = []
        # local variables holding a dataset or collection, or a key of self.data
        self.local_classes: dict[str, SourceClass] = {}
        self.local_keys: dict[str, str | None] = {}

    # ----- resolution -----

    def resolve(self, node: ast.AST) -> Any:
        """The module-level object an expression names, None if it names none."""
        if isinstance(node, ast.Name):
            return self.namespace.get(node.id)
        if isinstance(node, ast.Attribute):
            base = self.resolve(node.value)
            if isinstance(base, (ModuleType, type)):
                return getattr(base, node.attr, None)
        return None

    def type_argument(self, node: ast.AST) -> SourceClass | None:
        """The dataset or collection class of the first argument of ``cast``."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value.split("[")[0]
            obj = self.namespace.get(name)
        elif isinstance(node, ast.Subscript):
            obj = self.resolve(node.value)
        else:
            obj = self.resolve(node)
        return obj if is_source_class(obj) else None

    def instance_class(self, node: ast.AST) -> SourceClass | None:
        """The dataset or collection class of the instance an expression gives."""
        if isinstance(node, ast.Name):
            return self.local_classes.get(node.id)
        if isinstance(node, ast.Call):
            func = self.resolve(node.func)
            if is_source_class(func):
                return func
            if func is typing.cast and len(node.args) == 2:
                return self.type_argument(node.args[0])
        return None

    def data_key(self, node: ast.AST) -> str | None | bool:
        """The key of ``self.data`` an expression reads: None if computed at run
        time, False if the expression reads no key."""
        if isinstance(node, ast.Call) and self.resolve(node.func) is typing.cast:
            node = node.args[1] if len(node.args) == 2 else node
        if isinstance(node, ast.Subscript) and is_self_attribute(node.value, "data"):
            return self.constant(node.slice)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and is_self_attribute(node.func.value, "data")
            and node.args
        ):
            return self.constant(node.args[0])
        if isinstance(node, ast.Name) and node.id in self.local_keys:
            return self.local_keys[node.id]
        return False

    @staticmethod
    def constant(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    @property
    def condition(self) -> str:
        return " and ".join(self.conditions)

    def read_key(self, key: str | None, method: str | None = None) -> None:
        if key is None:
            self.facts.dynamic_keys = True
        else:
            add_use(self.facts.keys, key, method, self.condition)

    # ----- statements -----

    def visit_block(self, statements: Iterable[ast.stmt]) -> None:
        """Visit statements; after ``if <test>: ... return``, the remaining
        statements run under ``not <test>``."""
        pushed = 0
        for statement in statements:
            self.visit(statement)
            if (
                isinstance(statement, ast.If)
                and not statement.orelse
                and isinstance(statement.body[-1], (ast.Return, ast.Raise))
            ):
                self.conditions.append(negate(statement.test))
                pushed += 1
        del self.conditions[len(self.conditions) - pushed :]

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.visit_block(node.body)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        self.conditions.append(ast.unparse(node.test))
        self.visit_block(node.body)
        self.conditions.pop()
        if node.orelse:
            self.conditions.append(negate(node.test))
            self.visit_block(node.orelse)
            self.conditions.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        key = self.data_key(node.value)
        cls = self.instance_class(node.value) if key is False else None
        for target in node.targets:
            if isinstance(target, ast.Name):
                if key is not False:
                    self.local_keys[target.id] = key  # type: ignore[assignment]
                elif cls is not None:
                    self.local_classes[target.id] = cls

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is None or node.level:
            return
        module = importlib.import_module(node.module)
        for alias in node.names:
            self.namespace[alias.asname or alias.name] = getattr(
                module, alias.name, None
            )

    # ----- expressions -----

    def visit_Call(self, node: ast.Call) -> None:
        func = self.resolve(node.func)
        if is_source_class(func):
            add_use(self.facts.uses, node_id(func), None, self.condition)
        elif func is SourceInformation:
            self.facts.information.add("source")
        elif func is AssumptionInformation:
            self.facts.information.add("assumption")
        elif (
            inspect.isfunction(func)
            and in_package(func, self.package)
            and "." not in func.__qualname__  # a module-level function
        ):
            add_use(self.facts.uses, node_id(func), None, self.condition)

        if isinstance(node.func, ast.Attribute):
            base, method = node.func.value, node.func.attr
            key = self.data_key(base)
            cls = self.instance_class(base) if key is False else None
            if cls is None and is_source_class(self.resolve(base)):
                cls = self.resolve(base)  # a static or class method
            if key is not False:
                self.read_key(key, method)  # type: ignore[arg-type]
            elif cls is not None:
                add_use(self.facts.uses, node_id(cls), method, self.condition)
            if is_self(base) and method == "mark_used":
                for arg in node.args:
                    self.read_key(self.constant(arg))
            if is_self_attribute(base, "data") and method == "get" and node.args:
                self.read_key(self.constant(node.args[0]))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        key = self.data_key(node)
        if key is not False:
            self.read_key(key)  # type: ignore[arg-type]
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if is_self(node.value):
            self.facts.self_refs.add(node.attr)
        self.generic_visit(node)


# the comparison that is true when the key is false
INVERSE_COMPARISON: dict[type, type] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.Gt: ast.LtE,
    ast.LtE: ast.Gt,
}


def negate(test: ast.expr) -> str:
    """The condition under which ``test`` is false, written as plainly as possible."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return ast.unparse(test.operand)
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        inverse = INVERSE_COMPARISON[type(test.ops[0])]()
        return ast.unparse(ast.Compare(test.left, [inverse], test.comparators))
    return ast.unparse(ast.UnaryOp(op=ast.Not(), operand=test))


def function_tree(func: Callable) -> ast.AST | None:
    """The syntax tree of a function, None if its source is not available."""
    try:
        source = textwrap.dedent(inspect.getsource(func))
    except (OSError, TypeError):
        return None
    return ast.parse(source).body[0]


def function_facts(func: Callable, package: str) -> Facts:
    tree = function_tree(func)
    if tree is None:
        return Facts()
    visitor = FactVisitor(func.__globals__, package)  # type: ignore[attr-defined]
    visitor.visit(tree)
    return visitor.facts


def underlying_function(member: Any) -> Callable | None:
    """The function behind a method, property or cached property."""
    if isinstance(member, (staticmethod, classmethod)):
        member = member.__func__
    elif isinstance(member, property):
        member = member.fget
    elif isinstance(member, (cached_property, _CachedProperty)):
        member = member.func
    return member if inspect.isfunction(member) else None


def own_members(cls: type, package: str) -> dict[str, Callable]:
    """The functions of a class and of its bases in the package, by name."""
    members: dict[str, Callable] = {}
    for base in reversed(cls.__mro__):
        if base is cls or in_package(base, package):
            for name, member in vars(base).items():
                func = underlying_function(member)
                if func is not None:
                    members[name] = func
    return members


def method_closure(
    members: dict[str, Callable],
    name: str,
    skip: Callable[[str], bool],
    package: str,
) -> Facts:
    """The facts of a method and of the methods of its class it calls."""
    facts = Facts()
    pending, seen = [name], set()
    while pending:
        current = pending.pop()
        if current in seen or current not in members:
            continue
        seen.add(current)
        current_facts = function_facts(members[current], package)
        facts.merge(current_facts)
        pending.extend(ref for ref in current_facts.self_refs if not skip(ref))
    return facts


# ---------- the graph ----------


class SourceTree:
    """The elements of the package and every dataset, collection and function
    they reach."""

    def __init__(
        self,
        package: str,
        repository: str,
        commit: str = "main",
        raw_data: str = "data/raw_data",
    ):
        self.package = package
        self.repository = repository
        self.commit = commit
        self.raw_data = raw_data
        # the repository is the folder that holds the package
        self.root = Path(str(importlib.import_module(package).__file__)).parents[1]
        self.nodes: dict[str, dict[str, Any]] = {}
        self.pending: list[Any] = []
        self.elements = self.collect_elements()
        while self.pending:
            obj = self.pending.pop()
            if node_id(obj) not in self.nodes:
                self.nodes[node_id(obj)] = self.describe(obj)
        self.prune_functions()

    def prune_functions(self) -> None:
        """Remove the functions that reach no dataset or collection."""
        functions = {k for k, n in self.nodes.items() if n["kind"] == "function"}
        relevant: set[str] = set()
        changed = True
        while changed:
            changed = False
            for target in functions - relevant:
                if any(
                    use["id"] not in functions or use["id"] in relevant
                    for use in self.nodes[target]["uses"]
                ):
                    relevant.add(target)
                    changed = True
        for target in functions - relevant:
            del self.nodes[target]
        use_lists = [n["uses"] for n in self.nodes.values() if "uses" in n]
        use_lists += [
            m["uses"]
            for n in self.nodes.values()
            for m in n.get("methods", {}).values()
        ]
        use_lists += [
            a["uses"] for e in self.elements.values() for a in e["attributes"].values()
        ]
        for uses in use_lists:
            uses[:] = [use for use in uses if use["id"] in self.nodes]

    def to_dict(self) -> dict[str, Any]:
        return {"elements": self.elements, "nodes": self.nodes}

    # ----- elements -----

    def collect_elements(self) -> dict[str, dict[str, Any]]:
        import_package(self.package)
        sectors: dict[str, list[str]] = {}
        for sector_name, sector_cls in Sector._sector_registry.items():
            if in_package(sector_cls, self.package):
                for element_cls in sector_cls().elements:
                    sectors.setdefault(element_cls.name, []).append(sector_name)
        elements = {}
        for cls in sorted(subclasses(Element), key=lambda c: c.name.lower()):
            if in_package(cls, self.package) and not inspect.isabstract(cls):
                elements[cls.name] = {
                    "class": cls.__name__,
                    "type": element_type(cls, self.package),
                    "sectors": sorted(sectors.get(cls.name, [])),
                    "doc": summary(cls),
                    "code": self.code_url(cls),
                    "attributes": self.attributes(cls),
                }
        return elements

    def attributes(self, cls: type) -> dict[str, dict[str, Any]]:
        members = own_members(cls, self.package)
        setters = {
            name.removeprefix("_set_"): func
            for name, func in members.items()
            if name.startswith("_set_") and in_package(func, self.package)
        }

        def skip(ref: str) -> bool:
            return ref.startswith("_set_") or ref in setters

        attributes = {}
        for name, setter in sorted(setters.items()):
            facts = method_closure(members, f"_set_{name}", skip, self.package)
            attributes[name] = {
                "doc": summary(setter),
                "code": self.code_url(setter),
                "uses": self.uses(facts),
                "depends_on": sorted(
                    ref for ref in facts.self_refs if ref in setters and ref != name
                ),
                "information": sorted(facts.information),
            }
        return attributes

    # ----- datasets, collections and functions -----

    def uses(self, facts: Facts) -> list[dict[str, Any]]:
        """The uses of a function, queueing every object used for description."""
        for target in facts.uses:
            self.pending.append(OBJECTS[target])
        return [
            {"id": target, **use_entry(use)}
            for target, use in sorted(facts.uses.items())
        ]

    def describe(self, obj: Any) -> dict[str, Any]:
        node = {
            "name": getattr(obj, "name", obj.__name__),
            "class": obj.__qualname__,
            "doc": summary(obj),
            "code": self.code_url(obj),
        }
        if inspect.isfunction(obj):
            facts = function_facts(obj, self.package)
            return node | {"kind": "function", "uses": self.uses(facts)}
        if issubclass(obj, DatasetCollection):
            return node | {"kind": "collection", **self.collection(obj)}
        return node | {"kind": "dataset", **self.dataset(obj)}

    def collection(self, cls: type) -> dict[str, Any]:
        members = own_members(cls, self.package)
        inputs = collection_inputs(cls, members.get("_get_data"), self.package)
        for target in inputs.values():
            self.pending.append(OBJECTS[target])
        methods = {}
        for name in members:
            if name.startswith("__") or name == "_get_data":
                continue
            facts = method_closure(members, name, lambda ref: False, self.package)
            methods[name] = {
                "keys": {k: use_entry(u) for k, u in sorted(facts.keys.items())},
                "dynamic": facts.dynamic_keys,
                # datasets the method instantiates itself, outside _get_data
                "uses": self.uses(facts),
            }
        return {"inputs": inputs, "methods": methods}

    def dataset(self, cls: type) -> dict[str, Any]:
        facts = Facts()
        for name, func in own_members(cls, self.package).items():
            if name not in ("_set_metadata", "_set_path"):
                facts.merge(function_facts(func, self.package))
        facts.uses.pop(node_id(cls), None)
        module_source = inspect.getsource(inspect.getmodule(cls))  # type: ignore[arg-type]
        return {
            "metadata": metadata(cls),
            "raw": [self.raw_file(path) for path in raw_paths(cls)],
            "downloads": bool(DOWNLOAD_PATTERN.search(module_source)),
            "uses": self.uses(facts),
        }

    # ----- links -----

    def code_url(self, obj: Any) -> str | None:
        try:
            path = Path(inspect.getsourcefile(obj) or "")
            line = inspect.getsourcelines(obj)[1]
        except (OSError, TypeError):
            return None
        if path.is_relative_to(self.root):
            relative = path.relative_to(self.root).as_posix()
            return f"{self.repository}/blob/{self.commit}/{relative}#L{line}"
        return None

    def raw_file(self, path: str) -> dict[str, Any]:
        """A raw data path, linked if it is committed to the repository."""
        relative = f"{self.raw_data}/{path}"
        tracked = any(
            file == relative or file.startswith(relative.rstrip("/") + "/")
            for file in self.tracked_files
        )
        url = f"{self.repository}/tree/{self.commit}/{relative}" if tracked else None
        return {"path": path, "url": url}

    @cached_property
    def tracked_files(self) -> list[str]:
        try:
            output = subprocess.run(
                ["git", "ls-files", self.raw_data],
                cwd=self.root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            return []
        return output.splitlines()


def collection_inputs(
    cls: type, get_data: Callable | None, package: str
) -> dict[str, str]:
    """The inputs of a collection by key, read from ``_get_data``: the entries of
    dictionary displays, module-level dictionaries of classes such as
    ``{name: cls(...) for name, cls in SOURCES.items()}``, and any other class
    instantiated, under its ``name``."""
    tree = function_tree(get_data) if get_data is not None else None
    if tree is None:
        return {}
    visitor = FactVisitor(get_data.__globals__, package)  # type: ignore[union-attr]
    inputs: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                target = visitor.instance_class(value)
                if key is not None and target is not None:
                    inputs[FactVisitor.constant(key) or target.name] = node_id(target)
        elif isinstance(node, ast.Name):
            value = visitor.resolve(node)
            if isinstance(value, dict) and all(map(is_source_class, value.values())):
                inputs |= {key: node_id(target) for key, target in value.items()}
    for node in ast.walk(tree):
        target = visitor.instance_class(node)
        if target is not None and node_id(target) not in inputs.values():
            inputs[target.name] = node_id(target)
    return inputs


def metadata(cls: type) -> dict[str, Any] | None:
    """The metadata of a dataset, read without loading its data."""
    instance: Any = object.__new__(cls)
    instance.source_path = None
    try:
        meta = instance._set_metadata()
    except Exception as error:  # a dataset whose metadata needs its data
        logger.warning(f"No metadata for {cls.__name__}: {error}")
        return None
    link = f"https://doi.org/{meta.doi}" if meta.doi else meta.url
    if meta.doi and meta.doi.startswith("http"):
        link = meta.doi
    return {
        "citation": meta.to_str(),
        "short": f"{meta.author[0]} ({meta.publication_year})",
        "link": link,
    }


def raw_paths(cls: type) -> list[str]:
    """The paths below the raw data folder that ``_set_path`` returns."""
    func = underlying_function(vars(cls).get("_set_path"))
    tree = function_tree(func) if func is not None else None
    if tree is None:
        return []
    namespace = func.__globals__ | dict(vars(cls))  # type: ignore[union-attr]
    paths = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            parts = path_parts(node.value, namespace)
            if parts:
                paths.append("/".join(parts))
    return paths


def path_parts(node: ast.AST, namespace: dict[str, Any]) -> list[str] | None:
    """The parts of a path below ``self.source_path``, None for other paths."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = path_parts(node.left, namespace)
        return None if left is None else left + path_value(node.right, namespace)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "joinpath":
            base = path_parts(node.func.value, namespace)
            if base is None:
                return None
            for arg in node.args:
                base += path_value(arg, namespace)
            return base
    if isinstance(node, ast.Call) and ast.unparse(node.func) == "Path" and node.args:
        return path_parts(node.args[0], namespace)
    if ast.unparse(node) == "self.source_path":
        return []
    return None


def path_value(node: ast.AST, namespace: dict[str, Any]) -> list[str]:
    """The path parts of an expression: constants, module or class constants."""
    if isinstance(node, ast.Starred):
        node = node.value
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    name = ast.unparse(node).removeprefix("self.")
    value = namespace.get(name)
    if isinstance(value, (str, Path)):
        return [str(value)]
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return list(value)
    return [f"{{{ast.unparse(node)}}}"]


# ---------- helpers ----------


def import_package(name: str) -> None:
    package = importlib.import_module(name)
    for module in pkgutil.walk_packages(package.__path__, f"{name}."):
        importlib.import_module(module.name)


def subclasses(cls: type[T]) -> set[type[T]]:
    result: set[type[T]] = set()
    for sub in cls.__subclasses__():
        result |= {sub} | subclasses(sub)
    return result


def element_type(cls: type, package: str) -> str:
    """The name of the first ZEN-creator class an element inherits from."""
    for base in cls.__mro__[1:]:
        if not in_package(base, package):
            return re.sub(r"(?<!^)(?=[A-Z])", " ", base.__name__).lower()
    return "element"


def summary(obj: Any) -> str:
    """The first paragraph of a docstring."""
    doc = inspect.getdoc(obj) or ""
    return " ".join(doc.split("\n\n")[0].split())


def source_tree(
    package: str,
    repository: str,
    commit: str = "main",
    raw_data: str = "data/raw_data",
) -> dict[str, Any]:
    """Return the elements of a package and every dataset, collection and function
    they reach.

    The package is imported, and its elements, datasets and dataset collections are
    read from the code without loading any data. The package must be installed from
    its repository (for example with ``pip install -e``), since links to the code
    are relative to the folder that holds the package.

    Args:
        package: Name of the package, for example ``"zen_europe"``.
        repository: URL of the GitHub repository, to link the code and raw data.
        commit: Commit, branch or tag that the links point to.
        raw_data: Folder with the raw data, relative to the repository. A raw file
            is only linked if the repository tracks it.

    Returns:
        A dictionary with the "elements" by name, each with its "attributes" and
        what these use, and the "nodes": the datasets, collections and functions
        by id, with what they use, read, cite and load.
    """
    return SourceTree(package, repository, commit, raw_data).to_dict()
