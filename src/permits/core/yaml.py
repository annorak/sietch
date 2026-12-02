"""Read reviewed configuration without silently dropping duplicate keys."""

from typing import Any

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode


class _ConfigLoader(yaml.SafeLoader):
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ConstructorError(
                None, None, "duplicate configuration key", node.start_mark
            )
        return mapping


def parse_yaml(data: bytes) -> object:
    return yaml.load(data, Loader=_ConfigLoader)
