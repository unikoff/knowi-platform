import unittest
import xml.etree.ElementTree as ET

from tooling.ci.normalize_junit_results import normalize
from tooling.ci.selected_test_results import InvalidEvidence


class JunitTests(unittest.TestCase):
    def test_identity_preserves_class_and_parameterization(self):
        xml = ET.fromstring('<testsuite><testcase classname="tests.mod.TestClass" name="test_case[x-y]"/></testsuite>')
        mapping = {'tests.mod.TestClass::test_case[x-y]': 'tests/mod.py::TestClass::test_case[x-y]'}
        self.assertEqual(normalize(xml, mapping), [{'id': 'tests/mod.py::TestClass::test_case[x-y]', 'outcome': 'passed', 'attempt': 1}])
    def test_skipped_is_not_execution(self):
        xml = ET.fromstring('<testsuites><testsuite><testcase classname="tests.restore" name="test_restore"><skipped message="opt-in required"/></testcase></testsuite></testsuites>')
        self.assertEqual(normalize(xml, {'tests.restore::test_restore': 'tests/restore.py::test_restore'})[0]['outcome'], 'skipped')
    def test_discovered_but_not_run_is_not_passed(self):
        xml = ET.fromstring('<testsuite><testcase classname="a" name="b" status="notrun" result="suppressed"/></testsuite>')
        self.assertEqual(normalize(xml, {'a::b':'a.py::b'})[0]['outcome'], 'notrun')
    def test_suite_level_error_cannot_be_hidden(self):
        xml = ET.fromstring('<testsuite tests="1" errors="1"><testcase classname="a" name="b"/></testsuite>')
        with self.assertRaises(InvalidEvidence): normalize(xml, {'a::b':'a.py::b'})
    def test_unknown_and_duplicate_cases_fail(self):
        xml = ET.fromstring('<testsuite><testcase classname="a" name="b"/><testcase classname="a" name="b"/></testsuite>')
        with self.assertRaises(InvalidEvidence): normalize(xml, {'a::b':'a.py::b'})
        with self.assertRaises(InvalidEvidence): normalize(xml, {'a::c':'a.py::c'})


if __name__ == '__main__':
    unittest.main()
