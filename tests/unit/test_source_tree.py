"""Unit tests for source_tree."""

from __future__ import annotations

import ast
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pytest

from zen_creator import (
    Dataset,
    DatasetCollection,
    MetaData,
    Sector,
    source_tree,
)
from zen_creator.utils.source_tree import FactVisitor, node_id

PACKAGE = "zen_creator_source_tree_demo"
REPOSITORY = "https://example.org/demo"

DATASET = '''
    from pathlib import Path

    from zen_creator import Dataset, MetaData


    class DemoDataset(Dataset[None]):
        """A dataset of the demo package."""

        name = "demo_dataset"

        def _set_metadata(self) -> MetaData:
            return MetaData(
                name=self.name,
                title="Demo",
                author=["Ada Lovelace"],
                publication="Journal",
                publication_year=2026,
                url="https://example.org/demo.csv",
            )

        def _set_path(self) -> Path:
            return self.source_path / "01-demo" / "demo.csv"

        def _set_data(self) -> None:
            return None

        def get_demand(self, element):
            return element
'''

COLLECTION = """
    from zen_creator import DatasetCollection

    from .dataset import DemoDataset


    class DemoCollection(DatasetCollection):
        \"\"\"A collection of the demo package.\"\"\"

        name = "demo_collection"

        def _get_data(self):
            return {"first": DemoDataset(self.source_path)}

        def get_demand(self, element):
            return self.data["first"].get_demand(element)
"""

ELEMENT = '''
    from zen_creator import AssumptionInformation, Carrier, Sector

    from .collection import DemoCollection


    class DemoCarrier(Carrier):
        """A carrier of the demo package."""

        name = "demo_carrier"

        def _set_demand(self):
            return DemoCollection(self.source_path).get_demand(self)

        def _set_price_shed_demand(self):
            if self.settings.demo.flag:
                return DemoCollection(self.source_path).get_demand(self)
            return AssumptionInformation(description="chosen")


    class DemoSector(Sector):
        name = "demo_sector"

        def __init__(self) -> None:
            super().__init__()
            self.elements = [DemoCarrier]
'''


@pytest.fixture
def demo_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """The source tree of a small package written to a temporary folder."""
    package = tmp_path / PACKAGE
    package.mkdir()
    files = {"dataset": DATASET, "collection": COLLECTION, "element": ELEMENT}
    (package / "__init__.py").write_text("")
    for name, source in files.items():
        (package / f"{name}.py").write_text(textwrap.dedent(source))
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        yield source_tree(PACKAGE, REPOSITORY)
    finally:
        Sector._sector_registry.pop("demo_sector", None)
        for module in [m for m in sys.modules if m.split(".")[0] == PACKAGE]:
            del sys.modules[module]


def node_of(tree: dict, class_name: str) -> dict[str, Any]:
    return next(n for n in tree["nodes"].values() if n["class"] == class_name)


def uses_of(tree: dict, attribute: str) -> dict[str, dict]:
    uses = tree["elements"]["demo_carrier"]["attributes"][attribute]["uses"]
    return {use["id"].rsplit(".", 1)[1]: use for use in uses}


# ---------- reading a function ----------


class _Dataset(Dataset[pd.DataFrame]):
    name = "source_tree_test_dataset"

    def _set_metadata(self) -> MetaData:
        return MetaData(
            name=self.name,
            title="Test",
            author=["Test"],
            publication="Test",
            publication_year=2026,
            url="https://example.org",
        )

    def _set_path(self) -> Path | None:
        return None

    def _set_data(self) -> pd.DataFrame:
        return pd.DataFrame()


class _Collection(DatasetCollection):
    name = "source_tree_test_collection"

    def _get_data(self) -> dict[str, Dataset | DatasetCollection]:
        return {}


def helper() -> _Dataset:
    return _Dataset(None)


def facts(source: str, package: str = "zen_creator", **namespace: Any):
    """The facts of the function in source, with the names of namespace."""
    visitor = FactVisitor({"cast": cast, **namespace}, package)
    visitor.visit(ast.parse(textwrap.dedent(source)).body[0])
    return visitor.facts


def test_use_with_method_and_condition_after_early_return() -> None:
    """An instantiation after an early return runs under the negated test."""
    result = facts(
        """
        def _set_x(self):
            if not self.settings.flag:
                return self.x
            dataset = _Dataset(self.source_path)
            return dataset.get_x(2019)
        """,
        _Dataset=_Dataset,
    )
    use = result.uses[node_id(_Dataset)]
    assert use["methods"] == {"get_x"}
    assert use["conditions"] == {"self.settings.flag"}


def test_use_in_else_branch_is_negated() -> None:
    """The else branch of an if runs under the negated test."""
    result = facts(
        """
        def _set_x(self):
            if self.settings.flag:
                return self.x
            else:
                return _Collection(self.source_path).get_x(1)
        """,
        _Collection=_Collection,
    )
    assert result.uses[node_id(_Collection)]["conditions"] == {"not self.settings.flag"}


def test_negated_comparison_is_inverted() -> None:
    """A comparison is negated by inverting it."""
    result = facts(
        """
        def get_x(self, name):
            if name == "wind":
                return 0
            return _Dataset(self.source_path).get_x(2019)
        """,
        _Dataset=_Dataset,
    )
    assert result.uses[node_id(_Dataset)]["conditions"] == {"name != 'wind'"}


def test_data_keys_read_by_subscript_cast_and_mark_used() -> None:
    """Keys of self.data are read by subscript, get, cast and mark_used."""
    result = facts(
        """
        def get_x(self):
            first = cast(_Dataset, self.data["first"])
            self.mark_used("second")
            return first.get_x(2019) + self.data.get("third").value
        """,
        _Dataset=_Dataset,
    )
    assert set(result.keys) == {"first", "second", "third"}
    assert result.keys["first"]["methods"] == {"get_x"}
    # a key read through cast is a read, not a dataset instantiated in the method
    assert result.uses == {}
    assert not result.dynamic_keys


def test_key_computed_at_run_time_is_dynamic() -> None:
    """A key that is not a constant cannot be resolved."""
    assert facts("def get_x(self, name):\n    return self.data[name]").dynamic_keys


def test_function_of_the_package_is_a_use() -> None:
    """A module-level function of the package is a use, one of another is not."""
    source = "def get_x(self):\n    return helper()"
    package = helper.__module__.split(".")[0]
    assert node_id(helper) in facts(source, package, helper=helper).uses
    assert facts(source, "another_package", helper=helper).uses == {}


# ---------- the tree of a package ----------


def test_elements_with_their_type_and_sector(demo_tree: dict) -> None:
    """The elements of the package are listed with the sectors they belong to."""
    element = demo_tree["elements"]["demo_carrier"]
    assert element["type"] == "carrier"
    assert element["sectors"] == ["demo_sector"]
    assert element["doc"] == "A carrier of the demo package."
    assert set(element["attributes"]) == {"demand", "price_shed_demand"}


def test_attribute_uses_collection_with_method_and_condition(demo_tree: dict) -> None:
    """An attribute uses the collections its setter instantiates."""
    demand = uses_of(demo_tree, "demand")["DemoCollection"]
    assert demand["methods"] == ["get_demand"]
    assert demand["conditions"] == []
    shed = uses_of(demo_tree, "price_shed_demand")["DemoCollection"]
    assert shed["conditions"] == ["self.settings.demo.flag"]
    attributes = demo_tree["elements"]["demo_carrier"]["attributes"]
    assert attributes["price_shed_demand"]["information"] == ["assumption"]


def test_collection_inputs_and_keys_read(demo_tree: dict) -> None:
    """A collection maps its keys to datasets and the methods read the keys."""
    collection = node_of(demo_tree, "DemoCollection")
    assert collection["kind"] == "collection"
    assert list(collection["inputs"]) == ["first"]
    keys = collection["methods"]["get_demand"]["keys"]
    assert keys == {"first": {"methods": ["get_demand"], "conditions": []}}


def test_dataset_metadata_and_raw_path(demo_tree: dict) -> None:
    """A dataset is cited with its metadata and reads the file of its path."""
    dataset = node_of(demo_tree, "DemoDataset")
    assert dataset["kind"] == "dataset"
    assert dataset["metadata"]["short"] == "Ada Lovelace (2026)"
    assert dataset["metadata"]["link"] == "https://example.org/demo.csv"
    assert [raw["path"] for raw in dataset["raw"]] == ["01-demo/demo.csv"]
    assert not dataset["downloads"]


def test_code_links_point_to_the_repository(demo_tree: dict) -> None:
    """The code is linked in the repository at the given commit."""
    code = demo_tree["elements"]["demo_carrier"]["code"]
    assert code.startswith(f"{REPOSITORY}/blob/main/{PACKAGE}/element.py#L")


def test_every_id_is_described(demo_tree: dict) -> None:
    """Every dataset and collection that is used has a description."""
    nodes = demo_tree["nodes"]
    for element in demo_tree["elements"].values():
        for attribute in element["attributes"].values():
            assert all(use["id"] in nodes for use in attribute["uses"])
    for node in nodes.values():
        assert all(target in nodes for target in node.get("inputs", {}).values())
