"""Unit tests for server/list_params.py (Missions/Reports query checks)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server'))

import list_params as lp  # noqa: E402

STATUSES = ('Active', 'Completed')


def parse(args, per_page=20, statuses=STATUSES, found=True):
    return lp.parse_list_args(args, per_page, statuses=statuses, allow_found=found)


class ValidInput(unittest.TestCase):
    def test_empty_gives_defaults(self):
        v, errors = parse({})
        self.assertEqual(errors, [])
        self.assertEqual(v, {'q': '', 'status': '', 'from': '', 'to': '', 'sort': 'newest',
                             'found': '', 'page': 1, 'per_page': 20})

    def test_all_valid_values_kept(self):
        v, errors = parse({'q': ' panabo ', 'status': 'Completed', 'from': '2026-11-01',
                           'to': '2026-11-30', 'sort': 'oldest', 'found': 'yes',
                           'page': '3', 'per_page': '50'})
        self.assertEqual(errors, [])
        self.assertEqual((v['q'], v['status'], v['from'], v['to'], v['sort'], v['found'],
                          v['page'], v['per_page']),
                         ('panabo', 'Completed', '2026-11-01', '2026-11-30', 'oldest', 'yes', 3, 50))

    def test_same_day_range_is_allowed(self):
        v, errors = parse({'from': '2026-11-30', 'to': '2026-11-30'})
        self.assertEqual(errors, [])
        self.assertEqual((v['from'], v['to']), ('2026-11-30', '2026-11-30'))

    def test_empty_fields_count_as_not_given(self):
        _, errors = parse({'from': '', 'to': '', 'page': '', 'per_page': '', 'status': ''})
        self.assertEqual(errors, [])

    def test_search_is_trimmed_to_max_length(self):
        v, _ = parse({'q': 'x' * 500})
        self.assertEqual(len(v['q']), lp.MAX_SEARCH_LEN)


class Dates(unittest.TestCase):
    def test_impossible_date_rejected(self):
        v, errors = parse({'from': '2026-13-40'})
        self.assertEqual(len(errors), 1)
        self.assertIn("'From' date '2026-13-40' is not a valid date", errors[0])
        self.assertEqual(v['from'], '')

    def test_other_iso_forms_rejected(self):
        # date.fromisoformat() accepts these on Python 3.11+; the form never sends them.
        for text in ('20261130', '2026-W48-1', '2026-11-30T00:00', 'yesterday'):
            _, errors = parse({'to': text})
            self.assertEqual(len(errors), 1, text)
            self.assertIn("'To' date", errors[0])

    def test_feb_29_only_in_leap_years(self):
        self.assertEqual(parse({'from': '2028-02-29'})[1], [])
        self.assertEqual(len(parse({'from': '2026-02-29'})[1]), 1)

    def test_from_after_to_rejected(self):
        v, errors = parse({'from': '2026-11-30', 'to': '2026-11-01'})
        self.assertEqual(errors, ["'From' date (2026-11-30) is after 'To' date (2026-11-01)."])
        self.assertEqual((v['from'], v['to']), ('', ''))


class Paging(unittest.TestCase):
    def test_bad_page_rejected(self):
        for text in ('0', '-1', 'abc', '1.5', ' +2', '٣'):
            _, errors = parse({'page': text})
            self.assertEqual(len(errors), 1, text)
            self.assertIn('Page', errors[0])

    def test_bad_page_size_rejected(self):
        for text in ('0', 'all', '-5'):
            _, errors = parse({'per_page': text})
            self.assertEqual(len(errors), 1, text)
            self.assertIn('Page size', errors[0])

    def test_page_size_capped(self):
        v, errors = parse({'per_page': '1000000'})
        self.assertEqual(errors, [])
        self.assertEqual(v['per_page'], lp.MAX_PER_PAGE)

    def test_default_page_size_also_capped(self):
        v, _ = parse({}, per_page=500)
        self.assertEqual(v['per_page'], lp.MAX_PER_PAGE)


class OtherFilters(unittest.TestCase):
    def test_unknown_status_rejected(self):
        _, errors = parse({'status': 'Deleted'})
        self.assertEqual(len(errors), 1)
        self.assertIn("Unknown status 'Deleted'", errors[0])

    def test_status_ignored_where_page_has_no_status_filter(self):
        v, errors = parse({'status': 'Deleted'}, statuses=())
        self.assertEqual((errors, v['status']), ([], ''))

    def test_unknown_sort_rejected(self):
        self.assertEqual(len(parse({'sort': 'random'})[1]), 1)

    def test_found_checked_only_where_offered(self):
        self.assertEqual(len(parse({'found': 'maybe'})[1]), 1)
        self.assertEqual(parse({'found': 'maybe'}, found=False)[1], [])

    def test_every_error_reported_at_once(self):
        _, errors = parse({'from': 'x', 'to': 'y', 'page': 'z'})
        self.assertEqual(len(errors), 3)


if __name__ == '__main__':
    unittest.main()
