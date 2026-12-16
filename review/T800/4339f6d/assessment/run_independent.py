"""Reuse independent real-flow cases unaffected by admission response changes."""
import importlib.util
import pathlib
import sys
import unittest
root=pathlib.Path(__file__).resolve().parents[4]
spec=importlib.util.spec_from_file_location('t800_independent',root/'review/T800/3d7d345/independent.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
names=['test_marker_shaped_values_keys_real_outer_marker_and_persistence','test_original_f1_controlled_allow_keeps_complete_evidence','test_f2_non_objects_rejected_before_request_and_valid_objects_supported','test_f2_missing_input_field_rejected','test_http_retry_identity','test_malformed_wire']
result=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(module.Correction(n) for n in names))
sys.exit(not result.wasSuccessful())
