import ast
import re
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _load_parser_functions() -> Dict[str, Any]:
    source_path = Path(__file__).with_name("main.py")
    syntax_tree = ast.parse(source_path.read_text(encoding="utf-8"))
    required_names = {
        "_parse_follower_count",
        "_follower_text_values",
        "_derive_follower_preset_values",
    }
    definitions = [
        node
        for node in syntax_tree.body
        if isinstance(node, ast.FunctionDef) and node.name in required_names
    ]
    if {definition.name for definition in definitions} != required_names:
        raise AssertionError("Could not locate all follower parser functions.")

    namespace: Dict[str, Any] = {
        "re": re,
        "Any": Any,
        "Dict": Dict,
        "List": List,
        "Optional": Optional,
        "Tuple": Tuple,
    }
    parser_module = ast.Module(body=definitions, type_ignores=[])
    exec(compile(parser_module, str(source_path), "exec"), namespace)
    return namespace


PARSER_FUNCTIONS = _load_parser_functions()
derive_follower_preset_values = PARSER_FUNCTIONS[
    "_derive_follower_preset_values"
]


class FollowerPresetParserTests(unittest.TestCase):
    def test_parses_all_confirmed_displayed_ranges(self) -> None:
        expected = {
            "Nano 0–10K": (0, 10_000, False),
            "Micro 10K–100K": (10_000, 100_000, False),
            "Mid 100K–500K": (100_000, 500_000, False),
            "Macro 500K–1M": (500_000, 1_000_000, False),
            "Mega 1M+": (1_000_000, None, True),
        }
        for display_text, expected_values in expected.items():
            with self.subTest(display_text=display_text):
                result = derive_follower_preset_values({
                    "display_text": display_text,
                })
                self.assertEqual(result[:3], expected_values)
                self.assertIsNone(result[4])

    def test_shared_input_constraints_and_other_context_are_ignored(self) -> None:
        result = derive_follower_preset_values({
            "display_text": "Micro 10K–100K",
            "context_text": "Nano 0–10K",
            "attributes": [
                {"name": "min", "value": "0", "source": "preset context"},
                {"name": "max", "value": "0", "source": "preset context"},
            ],
            "associated_inputs": [
                {
                    "name": "min_followers",
                    "value": "",
                    "attributes": [{"name": "min", "value": "0"}],
                },
                {
                    "name": "max_followers",
                    "value": "",
                    "attributes": [{"name": "min", "value": "0"}],
                },
            ],
        })
        self.assertEqual(result[:3], (10_000, 100_000, False))
        self.assertIsNone(result[4])

    def test_unparseable_display_text_returns_missing_values_and_error(self) -> None:
        result = derive_follower_preset_values({
            "display_text": "Micro",
            "context_text": "10K–100K",
            "attributes": [{"name": "data-min", "value": "10000"}],
        })
        self.assertEqual(result[:3], (None, None, None))
        self.assertIsNotNone(result[4])
        self.assertIn("display text", result[4])


if __name__ == "__main__":
    unittest.main()
