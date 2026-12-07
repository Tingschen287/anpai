"""Contract examples for approved memory-origin annotations."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator


def memory_schema():
    root = Path(__file__).resolve().parents[3]
    schemas = json.loads((root / 'contracts/openapi.json').read_text())['components']['schemas']
    schema = deepcopy(schemas['Memory'])
    schema['components'] = {'schemas': schemas}
    return schema


class OriginContractTests(unittest.TestCase):
    def test_approved_marker_is_optional_and_paired(self):
        schema = Draft202012Validator(memory_schema())
        ordinary = {'id': 'synthetic-id', 'content_ref': {'path': 'content/aa/synthetic.txt', 'sha256': 'a' * 64}}
        pending = {**ordinary, 'origin_status': 'pending_review', 'origin_reason': 'origin not verified'}
        self.assertTrue(schema.is_valid(ordinary))
        self.assertTrue(schema.is_valid(pending))
        for invalid in ({**ordinary, 'origin_status': 'pending_review'},
                        {**ordinary, 'origin_reason': 'missing status'},
                        {**pending, 'origin_reason': ''},
                        {**pending, 'origin_status': 'verified'}):
            self.assertFalse(schema.is_valid(invalid), invalid)
