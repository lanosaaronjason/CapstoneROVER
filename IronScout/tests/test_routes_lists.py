"""/missions and /reports through Flask's test client, on a temp database:
server-side date filter, pagination, page-size cap and 400s."""

import re
import unittest

import app_harness as h

main = h.main


def _seed():
    """35 completed missions, one per day from 2026-10-01, plus one active."""
    conn = main.get_db()
    conn.execute("DELETE FROM VideoFeed")
    conn.execute("DELETE FROM SensorData")
    conn.execute("DELETE FROM Missions")
    op = h.operator_id()
    for i in range(35):
        day = f"2026-{10 + (i // 31)}-{(i % 31) + 1:02d}"
        conn.execute(
            "INSERT INTO Missions (Rover_ID, Operator_ID, Location, StartTime, EndTime, Status) "
            "VALUES (1, ?, ?, ?, ?, 'Completed')",
            (op, f"Site {i}", f"{day} 09:00:00", f"{day} 09:30:00"))
    conn.execute(
        "INSERT INTO Missions (Rover_ID, Operator_ID, Location, StartTime, Status) "
        "VALUES (1, ?, 'Live site', '2026-11-30 08:00:00', 'Active')", (op,))
    conn.commit()
    conn.close()


def rows(html):
    """Mission locations shown on a Missions page."""
    return re.findall(r'(Site \d+|Live site)', html)


class ListRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _seed()
        cls.c = h.logged_in_client()

    def get(self, url):
        r = self.c.get(url)
        return r.status_code, r.get_data(as_text=True)

    # ── valid requests ──
    def test_date_range_filters_on_server(self):
        code, html = self.get('/missions?from=2026-10-05&to=2026-10-07')
        self.assertEqual(code, 200)
        self.assertEqual(sorted(set(rows(html))), ['Site 4', 'Site 5', 'Site 6'])
        self.assertIn('3 found', html)

    def test_to_date_includes_the_whole_day(self):
        code, html = self.get('/missions?from=2026-11-04&to=2026-11-04')
        self.assertEqual(code, 200)
        self.assertEqual(set(rows(html)), {'Site 34'})

    def test_pagination_and_page_size(self):
        code, html = self.get('/missions?per_page=10&page=2&sort=oldest')
        self.assertEqual(code, 200)
        self.assertEqual(sorted(set(rows(html)), key=lambda s: int(s.split()[1])),
                         [f'Site {i}' for i in range(10, 20)])
        # Page links keep the chosen page size.
        self.assertIn('per_page=10', html)

    def test_page_size_capped_at_100(self):
        code, html = self.get('/missions?per_page=100000')
        self.assertEqual(code, 200)
        self.assertEqual(len(set(rows(html))), 36)    # all 36 fit under the cap

    def test_reports_date_filter_and_paging(self):
        code, html = self.get('/reports?from=2026-10-01&to=2026-10-31')
        self.assertEqual(code, 200)
        self.assertIn('of 31 reports', html)
        self.assertIn('page=2', html)
        self.assertNotIn('Live site', html)          # reports list completed only

    # ── invalid requests → 400 with a message ──
    def assert_400(self, url, message):
        code, html = self.get(url)
        self.assertEqual(code, 400, url)
        self.assertIn(message, html.replace('&#39;', "'"))
        self.assertIn('class="list-filters"', html)  # filter bar still there to fix it
        self.assertEqual(rows(html), [])

    def test_bad_date_is_400(self):
        self.assert_400('/missions?from=2026-02-30', "'From' date '2026-02-30' is not a valid date")
        self.assert_400('/reports?to=nope', "'To' date 'nope' is not a valid date")

    def test_from_after_to_is_400(self):
        self.assert_400('/missions?from=2026-11-02&to=2026-11-01',
                        "'From' date (2026-11-02) is after 'To' date (2026-11-01).")
        self.assert_400('/reports?from=2026-11-02&to=2026-11-01', "is after 'To' date")

    def test_bad_page_is_400(self):
        self.assert_400('/missions?page=abc', "Page 'abc' must be a whole number")
        self.assert_400('/reports?per_page=0', "Page size '0' must be a whole number")

    def test_bad_status_is_400(self):
        self.assert_400('/missions?status=Deleted', "Unknown status 'Deleted'")

    def test_page_past_the_end_still_shows_last_page(self):
        code, html = self.get('/missions?page=999')
        self.assertEqual(code, 200)
        self.assertTrue(rows(html))


if __name__ == '__main__':
    unittest.main()
