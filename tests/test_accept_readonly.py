"""Test the live-acceptance driver entirely offline; native sources are never read."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')
_os.environ.setdefault('ICOST_READBACK_TIMEOUT', '0')
_os.environ.setdefault('ICOST_READBACK_INTERVAL', '0')

import unittest
from unittest.mock import patch

import accept_readonly
import icost
from icost_reader import IcostError
from test_icost import FixtureReader


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.reader = FixtureReader()
        self.reader.categories[0]['id'] = icost.TEST_ID + '0software'
        self.reader.records = [self.reader.saved_row(id=accept_readonly.EXPECTED_RECORD, timestamp=1793638005026.212)]

    def test_readonly_driver_checks_known_record_dates_preview_and_unchanged_book(self):
        with patch('icost.open_url', side_effect=AssertionError('No real opener allowed')):
            result = accept_readonly.verify(reader=self.reader)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['data']['writeRequestsDispatched'], 0)
        self.assertEqual(len(result['data']['checks']), 8)
        self.assertEqual(len(self.reader.records), 1)

    def test_changed_record_identity_is_a_failure_not_a_new_baseline(self):
        self.reader.records[0]['id'] = 'unexpected'
        with self.assertRaises(IcostError): accept_readonly.verify(reader=self.reader)

    def test_wrong_direction_is_not_accepted_as_the_known_expense(self):
        self.reader.records[0]['type'] = 1
        with self.assertRaises(IcostError): accept_readonly.verify(reader=self.reader)

    def test_seconds_instead_of_milliseconds_are_not_silently_accepted(self):
        original = self.reader
        def wrong_units(query):
            response = original(query)
            response['meta']['recordTimestampUnit'] = 'unix-seconds'
            return response
        with self.assertRaises(IcostError): accept_readonly.verify(reader=wrong_units)

    def test_accidental_dispatch_is_blocked_and_fails_even_if_exception_is_swallowed(self):
        original = icost.main
        def broken(arguments, **kwargs):
            if arguments[:2] == ['record', 'add']:
                try: kwargs['opener']('icost://expense?should-never-open')
                except IcostError: pass
            return original(arguments, **kwargs)
        with patch('icost.main', side_effect=broken), patch('icost.open_url', side_effect=AssertionError('Forbidden')):
            with self.assertRaises(IcostError): accept_readonly.verify(reader=self.reader)


if __name__ == '__main__':
    unittest.main()
