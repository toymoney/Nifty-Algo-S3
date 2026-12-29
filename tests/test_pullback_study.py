import unittest

from pullback_study import minutes, study

M = minutes('10:00')


class StudyTests(unittest.TestCase):
    A = (M, 100., 120., False)

    def test_comes_back_then_target(self):
        r = study(self.A, [(M, 90, 130, 80, 100), (M+1, 104, 106, 103, 105), (M+2, 105, 105, 99, 101), (M+3, 101, 121, 100, 120)])
        self.assertIsNone(r[1]); self.assertEqual(r[3], (100., 120., 'TARGET')); self.assertFalse(r['ran'])

    def test_keeps_falling_is_a_stop(self):
        r = study(self.A, [(M+1, 104, 106, 103, 105), (M+2, 103, 103, 88, 89)])
        self.assertEqual(r[3], (100., 90., 'SL')); self.assertEqual(r['now'][2], 'SL')

    def test_target_first_means_no_trade(self):
        r = study(self.A, [(M+1, 104, 121, 103, 105), (M+2, 103, 103, 95, 96)])
        self.assertTrue(r['ran']); self.assertTrue(all(r[w] is None for w in (1, 3, 5, 15, 30)))

    def test_expiry_day_exit(self):
        a = (minutes('14:40'), 100., 120., True)
        r = study(a, [(minutes('14:41'), 100, 101, 99, 100), (minutes('14:44'), 100, 101, 99, 98), (minutes('14:50'), 100, 130, 99, 125)])
        self.assertEqual(r[1], (100., 98, 'TIME'))


if __name__ == '__main__':
    unittest.main()
