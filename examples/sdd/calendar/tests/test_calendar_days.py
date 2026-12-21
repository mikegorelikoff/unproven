import unittest

from calendar_days import deadline


class DeadlineTests(unittest.TestCase):
    def test_zero_regression(self):
        self.assertEqual(deadline(0), 7)

    def test_inclusive_boundaries(self):
        self.assertEqual(deadline(-10000), -9993)
        self.assertEqual(deadline(10000), 10007)

    def test_seven_day_interval_for_every_integer_in_scope(self):
        for day in range(-10000, 10001):
            due = deadline(day)
            self.assertIs(type(due), int)
            self.assertEqual(due - day, 7, f"day={day}")
