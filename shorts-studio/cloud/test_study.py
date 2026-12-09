import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import actions_film as af
import study
from test_actions import DESIGN, fake_author, fake_join, fake_render, fake_synth, review_result

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
VIEWS = {'top': [
    {'title': 'The swirled bottle empties first', 'views': 3_000_000, 'likes': 90_000, 'seconds': 21, 'channel': 'A',
     'published': '2026-11-27', 'url': 'https://www.youtube.com/shorts/aaaaaaaaaaa'},
    {'title': 'Raisins dance in soda', 'views': 900_000, 'likes': 9_000, 'seconds': 18, 'channel': 'B',
     'published': '2026-12-01', 'url': 'https://www.youtube.com/shorts/bbbbbbbbbbb'},
    {'title': 'Why ice floats', 'views': 400_000, 'likes': 4_000, 'channel': 'C', 'published': 'bad',
     'url': 'https://www.youtube.com/shorts/ccccccccccc'},
    {'title': 'No link', 'views': 9_000_000},
    {'title': 'Spoon in the stream', 'views': 100_000, 'likes': 0, 'seconds': 0, 'channel': 'D',
     'published': '2026-12-06', 'url': 'https://www.youtube.com/shorts/ddddddddddd'}]}
ANSWER = {'findings': ['4 of 4 open on real footage of the object', '3 of 4 are under 22 seconds'],
          'blueprint': ['Open on the object already doing the surprising thing', 'Keep it under 22 seconds', '',
                        'On-screen text: one bold caption box with the first line'],
          'titleExample': 'The swirled bottle empties first', 'relevant': True}


class StudyTests(unittest.TestCase):
    def setUp(self):
        usage = patch('actions_film.require_usage', return_value={'sessionPercent': 20, 'weeklyPercent': 30})
        usage.start()
        self.addCleanup(usage.stop)

    def test_winners_are_ranked_with_their_daily_views_and_likes(self):
        found = study.winners(VIEWS, now=NOW)
        self.assertEqual([v['id'] for v in found], ['aaaaaaaaaaa', 'bbbbbbbbbbb', 'ccccccccccc', 'ddddddddddd'])
        self.assertEqual((found[0]['viewsPerDay'], found[0]['likesPer1000'], found[0]['seconds']), (300_000, 30.0, 21))
        self.assertIsNone(found[2]['viewsPerDay'])  # unknown date: no daily number is invented
        self.assertIsNone(found[3]['seconds'])
        self.assertEqual(study.winners({}), [])

    def test_the_ai_sees_one_picture_of_the_winners_and_writes_a_blueprint(self):
        asked = []

        async def ask(prompt, images):
            asked.append((prompt, images))
            return json.dumps(ANSWER)
        with tempfile.TemporaryDirectory() as d:
            result = asyncio.run(study.study_winners(ask, VIEWS, 'Kitchen physics', d, fetch=lambda vid: b'x' * 3000,
                                                     sheet=lambda pics, out: (Path(out).write_bytes(b'png'), out)[1]))
        prompt, images = asked[0]
        self.assertEqual(images, [b'png'])
        self.assertIn('1. "The swirled bottle empties first" (A): 3,000,000 views', prompt)
        self.assertIn('30.0 likes per 1,000 views, 21 s long', prompt)
        self.assertIn('Never copy anyone', prompt)
        self.assertEqual(result['blueprint'], ['Open on the object already doing the surprising thing', 'Keep it under 22 seconds'])
        self.assertTrue(result['relevant'])
        self.assertIn('automatic word-by-word captions', prompt)  # never a second copy of the captions
        self.assertIn('animated motion graphics', prompt)
        self.assertEqual(len(result['studied']), 4)
        block = study.study_block({**result}, 'Claude')
        self.assertIn('Claude studied 4 of them just now', block)
        self.assertIn('- Keep it under 22 seconds', block)
        self.assertIn('never copy their content', block)
        self.assertIn("lessons or the rules above, those win", block)
        self.assertNotIn('caption box', block)  # caption advice is dropped: our films already have captions
        off = study.study_block({**result, 'relevant': False}, 'Claude')
        self.assertIn('not about this subject, so only their general format applies', off)

    def test_nothing_to_study_or_a_failed_answer_changes_nothing(self):
        async def ask(prompt, images):
            return 'not json'
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(asyncio.run(study.study_winners(ask, {'top': VIEWS['top'][:2]}, 'x', d)))  # fewer than 3
            self.assertIsNone(asyncio.run(study.study_winners(ask, VIEWS, 'x', d, fetch=lambda vid: None)))  # no pictures
            self.assertIsNone(asyncio.run(study.study_winners(ask, VIEWS, 'x', d, fetch=lambda vid: b'x' * 3000,
                                                              sheet=lambda pics, out: (Path(out).write_bytes(b'p'), out)[1])))
        with self.assertRaises(ValueError):
            study.clean_study({'findings': ['x'], 'blueprint': []}, [])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'needs FFmpeg')
    def test_the_previews_become_one_portrait_contact_sheet(self):
        with tempfile.TemporaryDirectory() as d:
            pictures = []
            for n, size in enumerate(('480x360', '405x720', '320x180')):
                path = Path(d) / f'{n}.jpg'
                subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'color=c=red:s={size}', '-frames:v', '1',
                                str(path)], check=True)
                pictures.append(path.read_bytes())
            out = study.contact_sheet(pictures, Path(d) / 'sheet.png')
            probe = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=width,height', '-of', 'json', str(out)])
            stream = json.loads(probe)['streams'][0]
            self.assertEqual((stream['width'], stream['height']), (3 * 270 + 2 * 6, 480))  # gaps only between the previews

    def test_films_are_made_the_way_the_winners_are(self):
        asked = []

        async def studier(prompt, images):
            asked.append(prompt)
            return json.dumps(ANSWER)
        studier.ai_name = 'ChatGPT'
        with tempfile.TemporaryDirectory() as root:
            views = Path(root) / 'views.json'
            views.write_text(json.dumps(VIEWS))
            author = fake_author(DESIGN)
            args = af.parse_args(['--renderer', root, '--out', str(Path(root) / 'out'), '--seed', 's', '--brief', 'Why bottles swirl',
                                  '--ideas', str(Path(root) / 'none.json'), '--views', str(views)])
            with patch('study.fetch_preview', lambda vid: b'x' * 3000), \
                    patch('study.contact_sheet', lambda pics, out: (Path(out).write_bytes(b'png'), out)[1]):
                result = asyncio.run(af.create(args, author=author, review=review_result(True), render=fake_render(),
                                               studier=studier, writers=[], synth=fake_synth, probe=lambda f: 3.0, join=fake_join))
            self.assertEqual(result['state'], 'ready', result)
            self.assertIn('about: Why bottles swirl', asked[0])
            self.assertIn('HOW THE MOST-VIEWED SHORTS ON THIS SUBJECT ARE MADE (ChatGPT studied 4', author.prompts[0])
            self.assertIn('- Open on the object already doing the surprising thing', author.prompts[0])
            self.assertEqual(result['study']['by'], 'ChatGPT')
            self.assertIn('Our film: Keep it under 22 seconds', af.summary_lines({'state': 'ready'}, {}, {}, result))
            # A retry that reuses the saved film, or no view data: no study.
            args = af.parse_args(['--renderer', root, '--out', str(Path(root) / 'out2'), '--seed', 't', '--brief', 'x',
                                  '--ideas', str(Path(root) / 'none.json')])
            result = asyncio.run(af.create(args, author=fake_author(DESIGN), review=review_result(True), render=fake_render(),
                                           studier=studier, writers=[], synth=fake_synth, probe=lambda f: 3.0, join=fake_join))
            self.assertIsNone(result['study'])
            self.assertEqual(len(asked), 1)

    def test_a_film_the_owner_asked_for_is_searched_by_its_first_words(self):
        import trends
        self.assertEqual(trends.search_phrase('Why do bottles swirl when you spin them before pouring, for teens. Upbeat.'),
                         'Why do bottles swirl when you spin them')
        self.assertEqual(trends.search_phrase('لماذا تطفو الزبيبة في الماء الغازي؟ للأطفال'), 'لماذا تطفو الزبيبة في الماء الغازي؟')
        self.assertIsNone(trends.query_views('Why bottles swirl', {}))  # no YouTube sign-in: nothing


if __name__ == '__main__':
    unittest.main()


class CaptionTests(unittest.TestCase):
    def test_the_writer_never_puts_a_second_copy_of_the_captions_on_screen(self):
        from production import author_prompt
        prompt = author_prompt('Candles', 30)
        self.assertIn('Never show the narration as on-screen text anywhere else', prompt)
        self.assertIn('a second copy of the captions', prompt)

    def test_a_long_concept_note_is_trimmed_instead_of_failing_the_film(self):
        # Seen in a real run: "direction: String should have at most 1500 characters" failed a finished film.
        from production import parse_design
        from test_production import design
        film = parse_design(json.dumps({**design(), 'direction': 'A dark macro tabletop. ' * 120}))
        self.assertLessEqual(len(film['direction']), 1500)
        self.assertTrue(film['direction'].endswith('…'))
