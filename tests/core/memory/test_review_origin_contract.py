"""Contract examples for the proposed memory-origin annotation (A2 remains frozen)."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from jsonschema import Draft7Validator


def memory_schemas():
    root = Path(__file__).resolve().parents[3]
    api = json.loads((root / 'contracts/openapi.json').read_text())
    schemas = api['components']['schemas']
    frozen = deepcopy(schemas['Memory'])
    frozen['components'] = {'schemas': schemas}
    proposed = deepcopy(frozen)
    proposed['properties']['origin_status'] = {'const': 'pending_review'}
    proposed['properties']['origin_reason'] = {'type': 'string', 'minLength': 1}
    proposed['allOf'] = [
        {'if': {'required': ['origin_status']}, 'then': {'required': ['origin_reason']}},
        {'if': {'required': ['origin_reason']}, 'then': {'required': ['origin_status']}},
    ]
    return frozen, proposed


class OriginContractTests(unittest.TestCase):
    def test_proposed_marker_is_paired_and_frozen_a2_has_not_changed(self):
        frozen, proposed = memory_schemas()
        ordinary = {'id': 'synthetic-id', 'content_ref': {'path': 'content/aa/synthetic.txt', 'sha256': 'a' * 64}}
        pending = {**ordinary, 'origin_status': 'pending_review', 'origin_reason': 'origin not verified'}
        self.assertTrue(Draft7Validator(frozen).is_valid(ordinary))
        self.assertFalse(Draft7Validator(frozen).is_valid(pending))
        self.assertTrue(Draft7Validator(proposed).is_valid(ordinary))
        self.assertTrue(Draft7Validator(proposed).is_valid(pending))
        for invalid in ({**ordinary, 'origin_status': 'pending_review'},
                        {**ordinary, 'origin_reason': 'missing status'},
                        {**pending, 'origin_reason': ''},
                        {**pending, 'origin_status': 'verified'}):
            self.assertFalse(Draft7Validator(proposed).is_valid(invalid), invalid)
