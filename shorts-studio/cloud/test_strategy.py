import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analytics  # noqa: E402
import strategy  # noqa: E402


def films(views, start_age=1.0, step=1.0):
    """Newest first, one film a day."""
    return [{'title': f'Film {i}', 'url': f'https://www.youtube.com/shorts/{i:011d}', 'views': v,
             'ageDays': start_age + i * step, 'viewsPerDay': round(v / (start_age + i * step), 1)}
            for i, v in enumerate(views)]


class StrategyTests(unittest.TestCase):
    def test_normal_is_the_median_of_grown_films_and_a_hit_is_three_times_it(self):
        rows = films([5000, 900, 1000, 1100, 1200, 1050], start_age=1)  # the 5,000 film is 1 day old
        normal = strategy.rate(rows)
        self.assertEqual(normal, 1075)  # median of the grown films (3+ days): 1000, 1100, 1200, 1050
        self.assertEqual(rows[0]['vsNormal'], 4.65)
        self.assertTrue(rows[0]['hit'])
        self.assertFalse(rows[1]['hit'])

    def test_a_channel_stuck_near_one_thousand_must_switch_its_format(self):
        rows = films([1000 + (i % 5) * 60 for i in range(32)], start_age=3)
        plan = strategy.summary(rows)
        self.assertEqual(plan['stage'], 'switch')
        self.assertEqual(plan['hits'], 0)
        self.assertIn('CHANGE THE IDEA', plan['directive'])
        self.assertIn(str(plan['hitBar']), plan['directive'])

    def test_a_new_format_is_not_judged_on_its_first_films(self):
        now = 1_000_000
        rows = films([1000] * 30, start_age=3)
        since = now - 9 * 86400  # format started 9 days ago: films 0-6 (ages 3-9 days) belong to it
        plan = strategy.summary(rows, since, now)
        self.assertEqual((plan['stage'], plan['films']), ('test', 7))
        self.assertIn('do not judge', plan['directive'])

    def test_after_a_hit_the_next_films_repeat_it_then_the_format_is_kept(self):
        rows = films([900, 1000, 6000, 1000, 1100, 950, 1000], start_age=3)
        plan = strategy.summary(rows)
        self.assertEqual((plan['stage'], plan['sinceHit']), ('repeat', 2))
        self.assertEqual(plan['hit']['title'], 'Film 2')
        self.assertIn('next 5 films exactly like it', plan['directive'])
        later = films([900, 1000, 1000, 1000, 1000, 1000, 6000, 1000, 1000], start_age=3)
        self.assertEqual(strategy.summary(later)['stage'], 'keep')

    def test_no_numbers_no_judgement(self):
        plan = strategy.summary([{'title': 'x', 'views': None, 'ageDays': 5}])
        self.assertEqual((plan['normal'], plan['stage'], plan['directive']), (None, 'test', ''))


class FormatTests(unittest.TestCase):
    NEW = {'name': 'Twin objects', 'recipe': 'Two identical things; one does the impossible.',
           'firstFrame': 'Both side by side, one already floating.', 'why': 'Best vsNormal'}

    def test_a_format_stays_until_the_numbers_say_switch(self):
        old = {'name': 'Hidden design', 'recipe': 'The hidden reason behind an object.', 'since': 100}
        kept = analytics.clean_format(self.NEW, old, 'test', 999)
        self.assertEqual((kept['name'], kept['since']), ('Hidden design', 100))
        self.assertEqual(kept['firstFrame'], self.NEW['firstFrame'])  # wording may be sharpened
        switched = analytics.clean_format(self.NEW, old, 'switch', 999)
        self.assertEqual((switched['name'], switched['since'], switched['previous']), ('Twin objects', 999, 'Hidden design'))
        self.assertEqual(analytics.clean_format(self.NEW, None, 'repeat', 5)['since'], 5)  # first format
        self.assertIsNone(analytics.clean_format('junk', None, 'switch', 5))

    def test_the_lessons_carry_the_format_and_plan_to_every_prompt(self):
        rows = films([1000 + i * 10 for i in range(25)], start_age=3)
        plan = strategy.summary(rows)
        prompt = analytics.lessons_prompt(rows, {'domain': 'Physics'}, plan, None, None)
        self.assertIn('"format": a NEW format', prompt)
        self.assertIn('vsNormal', prompt)
        self.assertIn('Sound-off test', prompt)
        raw = {'summary': 'Stuck at 1K.', 'rules': ['Show the result first'], 'format': self.NEW}
        lessons = analytics.clean_lessons(raw, rows, '', plan, {})
        self.assertEqual(lessons['format']['name'], 'Twin objects')
        self.assertEqual(lessons['plan']['stage'], 'switch')
        self.assertEqual(lessons['table'][0]['title'], 'Film 24')  # highest x normal first
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'lessons.json'
            path.write_text(json.dumps(lessons))
            block = analytics.lessons_block(path)
        self.assertIn('THE CHANNEL\'S FORMAT: "Twin objects"', block)
        self.assertIn('First frame: Both side by side', block)
        self.assertIn('a hit is', block)
        self.assertNotIn('CHANGE THE IDEA', block)  # the new format is what to follow now

    def test_keeping_a_format_asks_only_to_sharpen_it(self):
        rows = films([1000] * 5, start_age=3)
        plan = strategy.summary(rows, since=1)
        prompt = analytics.lessons_prompt(rows, {}, plan, None, {'name': 'Twin objects'})
        self.assertIn('the current format, kept', prompt)

    def test_numbers_before_a_film_are_against_the_normal(self):
        rows = films([4000, 1000, 1000, 1100, 900], start_age=3)
        table = analytics.numbers_table(rows)
        self.assertIn('Normal: 1000 views', table)
        self.assertIn('4.0x normal, A HIT', table)
        self.assertIn('WHAT THE NUMBERS SAY', table)
        self.assertNotIn('vsNormal', rows[0])  # the caller's rows are left as they were


if __name__ == '__main__':
    unittest.main()
