import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from production import ProductionManager, CloudProductions, RenderFailure, choose_voice, parse_design, author_prompt, render_isolated, render_config


def design():
    return {'title': 'The moving Earth', 'direction': 'An illustrated globe becomes a day/night diagram.',
        'language': 'en', 'narration': 'Earth turns, bringing each place into daylight and then night.',
        'source': "import React from 'react'; import {AbsoluteFill,useCurrentFrame} from 'remotion'; "
                  "export default function Video(){const f=useCurrentFrame();return <AbsoluteFill>" 
                  "<svg><circle r={100} cx={200+f} cy={400}/></svg></AbsoluteFill>}"}


class ProductionTests(unittest.TestCase):
    def test_cloud_creation_requires_pairing_and_valid_neural_voice(self):
        import os
        from unittest.mock import Mock, AsyncMock
        from fastapi.testclient import TestClient
        from modal_bridge import create_service
        backend=Mock()
        backend.active=False
        backend.close=AsyncMock()
        backend.start.return_value={'id':'a'*32,'state':'queued','message':'Creating'}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,{'STUDIO_ACCESS':'private-test-key'}), patch('production.CloudProductions',return_value=backend):
            with TestClient(create_service(root,render_image=object(),cloud_productions=True)) as client:
                body={'brief':'An illustrated eclipse','seconds':15,'voice':'auto'}
                self.assertEqual(client.post('/productions',json=body).status_code,401)
                self.assertEqual(client.get('/voices').status_code,401)
                self.assertEqual(client.get('/productions/'+'a'*32+'/video').status_code,401)
                backend.start.assert_not_called()
                headers={'Authorization':'Bearer private-test-key'}
                self.assertEqual(client.post('/productions',headers=headers,json={**body,'voice':'android-tts'}).status_code,422)
                backend.start.assert_not_called()
                response=client.post('/productions',headers=headers,json=body)
                self.assertEqual(response.status_code,202,response.text)
                backend.start.assert_called_once_with(body['brief'],15,'auto')
                backend.active=True
                self.assertEqual(client.post('/productions',headers=headers,json=body).status_code,409)

    def test_missing_cloud_video_is_a_clean_404(self):
        import os
        from unittest.mock import Mock, AsyncMock
        from fastapi.testclient import TestClient
        from modal_bridge import create_service
        backend=Mock()
        backend.status.side_effect=FileNotFoundError()
        backend.close=AsyncMock()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,{'STUDIO_ACCESS':'private-test-key'}), patch('production.CloudProductions',return_value=backend):
            with TestClient(create_service(root,render_image=object(),cloud_productions=True)) as client:
                response=client.get('/productions/'+'a'*32,headers={'Authorization':'Bearer private-test-key'})
                self.assertEqual(response.status_code,404)

    def test_cloud_job_is_spawned_and_survives_web_shutdown(self):
        from unittest.mock import Mock
        jobs={}
        worker=Mock()
        with tempfile.TemporaryDirectory() as root, patch('modal.Dict.from_name',return_value=jobs), patch('modal.Function.from_name',return_value=worker):
            cloud=CloudProductions(root,lambda:None,lambda:None)
            job=cloud.start('An eclipse',15,'auto')
            worker.spawn.assert_called_once_with(job['id'],'An eclipse',15,'auto')
            self.assertTrue(cloud.active)
            with self.assertRaises(RuntimeError):
                cloud.start('A duplicate film',15,'auto')
            asyncio.run(cloud.close())
            self.assertEqual(cloud.status(job['id'])['state'],'queued')
            jobs[job['id']].update(state='ready')
            self.assertFalse(cloud.active)

    def test_claude_authors_executable_animation_not_a_shape_timeline(self):
        result = parse_design(json.dumps(design()))
        self.assertIn('export default', result['source'])
        self.assertIn('ACTUAL ANIMATION CODE', author_prompt('Earth', 15))
        with self.assertRaises(ValueError):
            parse_design(json.dumps({**design(), 'source': 'x' * 250}))

    def test_director_opens_with_a_real_hook_and_protects_attention(self):
        prompt = author_prompt('How a rainbow forms', 30)
        self.assertIn('OPENING HOOK', prompt)
        self.assertIn('ATTENTION BUDGET', prompt)
        self.assertIn('No simultaneous moving', prompt)
        self.assertIn('soundMood', prompt)
        self.assertEqual(parse_design(json.dumps(design()))['soundMood'], 'subtle')
        self.assertEqual(parse_design(json.dumps({**design(), 'soundMood': 'quiet'}))['soundMood'], 'quiet')

    def test_a_finished_design_with_an_extra_field_or_a_note_after_it_is_kept(self):
        # Seen in a real run: a separate "hook" field, and text after the JSON, failed the film twice.
        film = {**design(), 'hook': 'Your shower curtain attacks you.',
                'sources': [{'title': 'Study', 'url': 'https://example.com', 'note': 'x'}]}
        result = parse_design(json.dumps(film) + '\n\nThe film follows the lessons above.')
        self.assertNotIn('hook', result)
        self.assertEqual(result['sources'], [{'title': 'Study', 'url': 'https://example.com', 'credit': ''}])
        with self.assertRaises(ValueError):
            parse_design('{"title": "broken"')

    def test_language_selects_neural_voice_and_rejects_android_voice_ids(self):
        self.assertEqual(choose_voice('auto', 'ar-LB'), 'ar-LB-RamiNeural')
        self.assertEqual(choose_voice('auto', 'en'), 'en-US-AndrewMultilingualNeural')
        with self.assertRaises(ValueError):
            choose_voice('android-installed-voice', 'en')

    def test_finished_video_retains_natural_speech_duration_and_original_source(self):
        async def scenario(root):
            calls = []
            async def author(prompt):
                calls.append(prompt)
                return json.dumps(design())
            async def voice(text, selected, path):
                path.write_bytes(b'neural speech')
            def render(image, film, audio, seconds, output):
                self.assertEqual(seconds, 19.2)  # 16.2 s of speech, 0.8 s hold, 2.2 s Like & Subscribe card
                self.assertEqual(film['source'], design()['source'])
                output.write_bytes(b'valid test fixture')
            manager = ProductionManager(root, author, object(), synth=voice, render=render, probe=lambda _:16.2)
            job = manager.start('Earth', 15, 'auto')
            with self.assertRaises(RuntimeError):
                manager.start('Another film', 15, 'auto')
            await manager.task
            state = manager.status(job['id'])
            self.assertEqual(state['state'], 'ready')
            self.assertEqual((state['width'], state['height'], state['fps']), (1080, 1920, 30))
            self.assertEqual(state['voice'], 'en-US-AndrewMultilingualNeural')
            self.assertEqual(len(calls), 1)
            with self.assertRaises(FileNotFoundError):
                manager.status('../../home/.claude')
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_render_failure_requests_real_code_repair_preserving_recorded_narration(self):
        async def scenario(root):
            prompts, sources = [], []
            async def author(prompt):
                prompts.append(prompt)
                film = design()
                if len(prompts)>1:
                    film['source'] += '\n// repaired'
                    film['narration'] = 'A changed narration must not replace already recorded speech.'
                return json.dumps(film)
            async def voice(text, selected, path):
                path.write_bytes(b'neural speech')
            def render(image, film, audio, seconds, output):
                sources.append(film['source'])
                if len(sources)==1:
                    raise RenderFailure('TSX compile failure')
                self.assertEqual(film['narration'], design()['narration'])
                output.write_bytes(b'video')
            manager=ProductionManager(root,author,object(),synth=voice,render=render,probe=lambda _:10)
            job=manager.start('Earth',15,'auto')
            await manager.task
            self.assertEqual(manager.status(job['id'])['state'],'ready')
            self.assertIn('TSX compile failure',prompts[1])
            self.assertNotEqual(sources[0],sources[1])
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_voice_failure_is_visible_without_using_phone_tts(self):
        async def scenario(root):
            async def author(_):return json.dumps(design())
            async def voice(*_):raise RuntimeError('Neural voice unavailable')
            manager=ProductionManager(root,author,object(),synth=voice)
            job=manager.start('Earth',15,'auto')
            await manager.task
            state=manager.status(job['id'])
            self.assertEqual(state['state'],'failed')
            self.assertEqual(state['message'],'Neural voice unavailable')
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_restarted_service_marks_abandoned_work_as_interrupted(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'productions'/('a'*32)
            path.mkdir(parents=True)
            (path/'status.json').write_text(json.dumps({'id':'a'*32,'state':'rendering'}))
            manager=ProductionManager(root,None,None)
            self.assertEqual(manager.status('a'*32)['state'],'failed')

    def test_generated_code_runs_without_network_secrets_or_credential_volume(self):
        with patch('modal.Sandbox.create',side_effect=RuntimeError('intercepted')) as create:
            with patch('modal.App.lookup',return_value=object()):
                with self.assertRaisesRegex(RuntimeError,'intercepted'):
                    render_isolated(object(), design(), Path('/tmp/test.mp3'),15,Path('/tmp/test.mp4'))
        args=create.call_args.kwargs
        self.assertTrue(args['block_network'])
        self.assertEqual(args['volumes'],{})
        self.assertEqual(args['secrets'],[])


if __name__=='__main__':
    unittest.main()


class SyncTests(unittest.TestCase):
    def test_beats_split_by_sentence_and_balance_words(self):
        from production import split_beats
        self.assertEqual(split_beats('A b c. D e. F g h i. J.'), ['A b c.', 'D e.', 'F g h i.', 'J.'])
        self.assertEqual(split_beats('A b c. D e. F g h i. J.', 2), ['A b c. D e.', 'F g h i. J.'])
        self.assertEqual(split_beats('one two three four five six', 3), ['one two', 'three four', 'five six'])

    def test_claude_beats_become_the_spoken_narration(self):
        film = {**design(), 'beats': ['Earth turns.', 'Day becomes night.']}
        parsed = parse_design(json.dumps(film))
        self.assertEqual(parsed['beats'], ['Earth turns.', 'Day becomes night.'])
        self.assertEqual(parsed['narration'], 'Earth turns. Day becomes night.')
        self.assertEqual(parse_design(json.dumps(design()))['beats'], [design()['narration']])

    def test_each_beat_is_recorded_and_scenes_get_measured_cues(self):
        async def scenario(root):
            spoken, joined = [], []
            async def author(prompt):
                return json.dumps({**design(), 'beats': ['Earth turns.', 'Day becomes night.', 'Then day again.']})
            async def voice(text, selected, path):
                spoken.append(text)
                path.write_bytes(text.encode())
            lengths = {'Earth turns.': 1.5, 'Day becomes night.': 2.0, 'Then day again.': 1.25}
            def probe(path):
                return lengths[path.read_text()]
            def join(parts, gap, output):
                joined.append((len(parts), gap))
                output.write_bytes(b'joined')
            seen = {}
            def render(image, film, audio, seconds, output):
                seen.update(cues=film['cues'], seconds=seconds, audio=audio.read_bytes(), film=dict(film))
                output.write_bytes(b'video')
            manager = ProductionManager(root, author, object(), synth=voice, render=render, probe=probe, join=join)
            job = manager.start('Earth', 30, 'auto')
            await manager.task
            self.assertEqual(manager.status(job['id'])['state'], 'ready')
            # One continuous take first; this voice gives no word timings, so each beat is recorded
            # and measured instead. Nothing is spoken after the story's last line.
            self.assertEqual(spoken, ['Earth turns. Day becomes night. Then day again.',
                                      'Earth turns.', 'Day becomes night.', 'Then day again.'])
            self.assertEqual(joined, [(3, 0.25)])
            self.assertEqual(render_config(seen['film'], 8.25)['endCard'], 2.2)
            self.assertEqual(seen['cues'], [
                {'start': 0.0, 'end': 1.5, 'text': 'Earth turns.'},
                {'start': 1.75, 'end': 3.75, 'text': 'Day becomes night.'},
                {'start': 4.0, 'end': 5.25, 'text': 'Then day again.'}])
            # The film ends just after the last word and the Like & Subscribe card, not at the requested 30 seconds.
            self.assertEqual(seen['seconds'], 8.25)
            self.assertEqual(seen['audio'], b'joined')
            self.assertEqual(manager.status(job['id'])['seconds'], 8.25)
            self.assertFalse(list((manager.root / job['id']).glob('beat-*.mp3')))
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_the_narration_is_recorded_in_one_take_and_scenes_follow_its_words(self):
        async def scenario(root):
            spoken = []
            async def author(prompt):
                return json.dumps({**design(), 'beats': ['Why does ice float?', "It's lighter than water.", 'So it stays on top!']})
            async def voice(text, selected, path):
                spoken.append(text)
                path.write_bytes(b'x' * 2000)
                if text.startswith('Why'):
                    times = [('Why', 0.0, 0.2), ('does', 0.2, 0.4), ('ice', 0.4, 0.7), ('float', 0.7, 1.1),
                             ("It's", 1.6, 1.8), ('lighter', 1.8, 2.2), ('than', 2.2, 2.4), ('water', 2.4, 2.9),
                             ('So', 3.4, 3.5), ('it', 3.5, 3.6), ('stays', 3.6, 3.9), ('on', 3.9, 4.0), ('top', 4.0, 4.4)]
                    path.with_suffix('.words.json').write_text(json.dumps([{'text': t, 'start': a, 'end': b} for t, a, b in times]))
            seen = {}
            def render(image, film, audio, seconds, output):
                seen.update(cues=film['cues'], words=film['words'], seconds=seconds)
                output.write_bytes(b'video')
            manager = ProductionManager(root, author, object(), synth=voice, render=render, probe=lambda _: 1.9,
                                        join=lambda parts, gap, out: out.write_bytes(b''.join(p.read_bytes() for p in parts)))
            job = manager.start('Ice', 30, 'auto')
            await manager.task
            self.assertEqual(manager.status(job['id'])['state'], 'ready')
            self.assertEqual(spoken[0], "Why does ice float? It's lighter than water. So it stays on top!")
            self.assertEqual(len(spoken), 1)  # the one take, and nothing after it
            self.assertEqual([(c['start'], c['end']) for c in seen['cues']], [(0.0, 1.1), (1.6, 2.9), (3.4, 4.4)])
            self.assertEqual(seen['words'][4]['text'], "It's")
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_beats_are_matched_to_word_timings_or_left_to_the_fallback(self):
        from production import align_beats
        words = [{'text': 'Ice', 'start': 0.1, 'end': 0.4}, {'text': 'floats', 'start': 0.4, 'end': 0.9},
                 {'text': '4', 'start': 1.2, 'end': 1.4}, {'text': 'degrees', 'start': 1.4, 'end': 1.9}]
        self.assertEqual(align_beats(['Ice floats.', '4 degrees.'], words),
                         [{'start': 0.0, 'end': 0.9, 'text': 'Ice floats.'}, {'start': 1.2, 'end': 1.9, 'text': '4 degrees.'}])
        # The voice said "four" for "4": that word is skipped and the beat starts at its next word.
        more = [{'text': w, 'start': 0.1 * i, 'end': 0.1 * i + 0.1} for i, w in enumerate('It is cold at'.split())]
        spelled = more + [{'text': 'four', 'start': 1.2, 'end': 1.4}, {'text': 'degrees', 'start': 1.4, 'end': 1.9}]
        self.assertEqual(align_beats(['It is cold at', '4 degrees.'], spelled)[1]['start'], 1.4)
        self.assertIsNone(align_beats(['Ice floats.', 'Water sinks.'], words[:2]))  # nothing for the second beat
        self.assertIsNone(align_beats(['Ice floats.'], []))
        self.assertIsNone(align_beats(['Ice floats.', 'Hot.'], [{'text': x, 'start': 0, 'end': 1} for x in 'abcdefgh']))

    def test_the_writer_is_told_to_explain_the_idea_completely_like_a_person(self):
        prompt = author_prompt('Tides', 30)
        self.assertIn('make complete sense from the first word to the last', prompt)
        self.assertIn('Never end mid-explanation', prompt)
        self.assertIn('real person talking to one friend', prompt)
        self.assertNotIn('connects back to the opening so the loop', prompt)
        self.assertIn('But there was a problem.', prompt)
        self.assertIn('the last sentence is a statement', prompt)
        self.assertIn('worded so the answer is yes or no', prompt)
        self.assertNotIn('occasional rhetorical question', prompt)

    def test_prompt_asks_for_cue_driven_scenes(self):
        prompt = author_prompt('Tides', 30)
        self.assertIn('cues[i].start*fps', prompt)
        self.assertIn('ONE PER SCENE', prompt)
        self.assertIn('Give each beat a visual action', prompt)
        self.assertIn('Keep the narration, every beat, and the animation source free', prompt)
        self.assertNotIn('claude-opus', prompt.lower())


class ViewsTests(unittest.TestCase):
    def test_word_timings_are_offset_per_beat_or_spread(self):
        async def scenario(root):
            async def author(prompt):
                return json.dumps({**design(), 'beats': ['Earth turns.', 'Day becomes night.'],
                                   'youtube': {'title': 'Why does Earth spin?', 'hashtags': ['#Earth']}})
            async def voice(text, selected, path):
                path.write_bytes(text.encode())
                if text == 'Earth turns.':
                    path.with_suffix('.words.json').write_text(json.dumps([
                        {'start': 0.1, 'end': 0.5, 'text': 'Earth'}, {'start': 0.55, 'end': 1.0, 'text': 'turns'}]))
            seen = {}
            def render(image, film, audio, seconds, output):
                seen.update(film)
                output.write_bytes(b'video')
            manager = ProductionManager(root, author, object(), synth=voice, render=render,
                                        probe=lambda p: 1.5 if p.read_text() == 'Earth turns.' else 2.0,
                                        join=lambda parts, gap, out: out.write_bytes(b'a'))
            job = manager.start('Earth', 30, 'auto', options={'captions': False})
            await manager.task
            self.assertEqual(manager.status(job['id'])['state'], 'ready')
            words = seen['words']
            self.assertEqual(words[:2], [{'start': 0.1, 'end': 0.5, 'text': 'Earth'}, {'start': 0.55, 'end': 1.0, 'text': 'turns'}])
            # The second beat had no timings: its words are spread across 1.75-3.75 s.
            self.assertEqual([w['text'] for w in words[2:]], ['Day', 'becomes', 'night.'])
            self.assertEqual(words[2]['start'], 1.75)
            self.assertAlmostEqual(words[-1]['end'], 3.75, places=2)
            self.assertFalse(seen['captions'])
            self.assertEqual(seen['youtube']['title'], 'Why does Earth spin?')
            from production import render_config
            config = render_config(seen, 4.55)
            self.assertEqual((config['captions'], len(config['words']), config['language']), (False, 5, 'en'))
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))

    def test_prompt_covers_retention_and_youtube_package(self):
        prompt = author_prompt('Tides', 30)
        for phrase in ('frame 0 must already show the hook', 'loop', 'y=1390..1530', 'youtube: the YouTube Shorts package'):
            self.assertIn(phrase, prompt)

    def test_youtube_pack_is_sanitized(self):
        from youtube import youtube_pack
        pack = youtube_pack({'title': 'Fallback', 'language': 'ar-LB', 'youtube': {
            'title': '<b>Why</b> is the sky blue?', 'description': 'Light scatters. What colour is your sky?',
            'hashtags': ['#Shorts', 'Sky Science!', '#physics', '#physics', 'a', 'b', 'c'], 'tags': ['sky, blue', 'x' * 500],
            'category': 'Science & Technology'}})
        self.assertEqual(pack['title'], 'bWhy/b is the sky blue? #Sky_Science #physics')
        # Topic first, then the wider subject (science, in Arabic) and discovery hashtags.
        self.assertEqual(pack['hashtags'][:3], ['#Shorts', '#Sky_Science', '#physics'])
        self.assertIn('#علوم', pack['hashtags'])
        self.assertIn('#هل_تعلم', pack['hashtags'])
        self.assertLessEqual(len(pack['hashtags']), 10)
        self.assertEqual(pack['tags'], ['sky  blue', 'x' * 60])
        self.assertEqual((pack['categoryId'], pack['language']), ('28', 'ar'))
        self.assertEqual(youtube_pack({'title': 'Plain'})['title'], 'Plain #plain #education')
        self.assertEqual(youtube_pack({'title': 'Plain'})['categoryId'], '27')


class HashtagTests(unittest.TestCase):
    def test_films_without_writer_hashtags_still_get_three_to_five(self):
        from youtube import youtube_pack
        pack = youtube_pack({'title': 'Why does the Moon cause tides?', 'language': 'en'})
        self.assertEqual(pack['hashtags'][:3], ['#Shorts', '#moon', '#cause'])
        for tag in ('#education', '#facts', '#didyouknow', '#tides'):
            self.assertIn(tag, pack['hashtags'])
        self.assertEqual(len(pack['hashtags']), 10)

    def test_reach_hashtags_follow_the_topic(self):
        from youtube import youtube_pack
        pack = youtube_pack({'title': 'Are No Two Snowflakes Alike?', 'language': 'en', 'youtube': {
            'hashtags': ['#snowflakes', '#winter'], 'reach': ['#science', '#physics', '#didyouknow', '#nature'],
            'category': 'Science & Technology'}}, ['#Fofowa'])
        self.assertEqual(pack['hashtags'], ['#Shorts', '#Fofowa', '#snowflakes', '#winter', '#science', '#physics',
                                            '#didyouknow', '#sciencefacts', '#facts', '#learnsomethingnew'])
        arabic = youtube_pack({'title': 'لماذا نرى القمر في النهار؟', 'language': 'ar'})
        self.assertEqual(arabic['hashtags'][0], '#Shorts')
        self.assertIn('#القمر', arabic['hashtags'])
        self.assertIn('#النهار', arabic['hashtags'])
        self.assertTrue(3 <= len(arabic['hashtags']) <= 10)

    def test_edited_hashtags_are_used_exactly(self):
        from youtube import youtube_pack
        pack = youtube_pack({'title': 'Moon tides', 'youtube': {'hashtags': ['#moon']}}, ['#tides', '#ocean'], exact=True)
        self.assertEqual(pack['hashtags'], ['#Shorts', '#tides', '#ocean'])
        many = youtube_pack({'title': 't'}, [f'#t{i}' for i in range(20)], exact=True)
        self.assertEqual(len(many['hashtags']), 10)

    def test_channel_hashtags_come_first_and_titles_stay_short(self):
        from youtube import youtube_pack
        pack = youtube_pack({'title': 'x' * 95, 'youtube': {'hashtags': ['#space']}}, extra=['Fofowa', '#science'])
        self.assertEqual(pack['hashtags'][:4], ['#Shorts', '#Fofowa', '#science', '#space'])
        self.assertLessEqual(len(pack['title']), 100)

    def test_channel_hashtags_are_read_from_settings(self):
        from youtube import channel_hashtags
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'settings.json'
            path.write_text(json.dumps({'hashtags': ['#Fofowa', '#science']}))
            self.assertEqual(channel_hashtags(path), ['#Fofowa', '#science'])
            self.assertEqual(channel_hashtags(Path(root) / 'missing.json'), [])


class VoiceFallbackTests(unittest.TestCase):
    def test_backup_voice_keeps_language_and_gender(self):
        from production import backup_voices
        self.assertEqual(backup_voices('en-US-AndrewMultilingualNeural'), ['en-US-GuyNeural'])
        self.assertEqual(backup_voices('ar-LB-LaylaNeural'), ['ar-SA-ZariyahNeural'])

    def test_busy_voice_service_falls_back_to_another_voice_then_offline(self):
        from production import VoiceUnavailable

        def run(online_works_for):
            async def scenario(root):
                async def author(_):
                    return json.dumps({**design(), 'beats': ['Earth turns.', 'Day becomes night.']})
                used = []
                async def online(text, voice, path):
                    used.append(('online', voice))
                    if voice not in online_works_for:
                        raise VoiceUnavailable('down')
                    path.write_bytes(b'a')
                async def offline(text, voice, path):
                    used.append(('offline', voice))
                    path.write_bytes(b'a')
                seen = {}
                def render(image, film, audio, seconds, output):
                    seen.update(film)
                    output.write_bytes(b'video')
                manager = ProductionManager(root, author, object(), synth=online, offline=offline, render=render,
                                            probe=lambda _: 2.0, join=lambda parts, gap, out: out.write_bytes(b'j'))
                job = manager.start('Earth', 30, 'auto')
                await manager.task
                return manager.status(job['id']), used, seen
            with tempfile.TemporaryDirectory() as root:
                return asyncio.run(scenario(root))

        state, used, seen = run({'en-US-GuyNeural'})
        self.assertEqual(state['state'], 'ready')
        # The whole film is recorded again with the backup voice, never a mix of voices.
        # (This voice gives no word timings: one take is tried, then each beat is recorded.)
        self.assertEqual(used, [('online', 'en-US-AndrewMultilingualNeural')] + [('online', 'en-US-GuyNeural')] * 3)
        self.assertNotIn('voiceNote', seen)

        state, used, seen = run(set())
        self.assertEqual(state['state'], 'ready')
        self.assertEqual(used[-2:], [('offline', 'en-US-AndrewMultilingualNeural')] * 2)
        self.assertIn('offline voice', seen['voiceNote'])
        self.assertEqual(len(seen['cues']), 2)

    def test_neural_voice_retries_then_reports_the_service_as_unavailable(self):
        import sys
        import types
        from production import VoiceUnavailable, neural_voice
        calls = []

        class Communicate:
            def __init__(self, text, voice, **_):
                calls.append(voice)

            async def stream(self):
                raise ConnectionError('server closed the socket')
                yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as root, patch.dict(sys.modules, {'edge_tts': types.SimpleNamespace(Communicate=Communicate)}):
            with self.assertRaises(VoiceUnavailable):
                asyncio.run(neural_voice('Hello there.', 'en-US-GuyNeural', Path(root) / 'a.mp3', waits=(0, 0)))
        self.assertEqual(len(calls), 3)

    def test_offline_voice_needs_an_installed_model(self):
        from production import VoiceUnavailable, offline_voice
        with tempfile.TemporaryDirectory() as root, patch.dict('os.environ', {'STUDIO_OFFLINE_VOICES': root}):
            with self.assertRaises(VoiceUnavailable):
                asyncio.run(offline_voice('Hello.', 'en-US-GuyNeural', Path(root) / 'a.mp3'))


class EndCardTests(unittest.TestCase):
    def test_end_card_can_be_turned_off(self):
        from production import END_CARD, render_config
        self.assertEqual(render_config({'endCard': True}, 9)['endCard'], END_CARD)
        self.assertEqual(render_config({'endCard': False}, 9)['endCard'], 0)

        async def scenario(root, options):
            async def author(_):
                return json.dumps(design())
            async def voice(text, selected, path):
                path.write_bytes(b'a')
            seen = {}
            def render(image, film, audio, seconds, output):
                seen.update(seconds=seconds, endCard=film['endCard'])
                output.write_bytes(b'video')
            manager = ProductionManager(root, author, object(), synth=voice, render=render, probe=lambda _: 5.0)
            manager.start('Earth', 15, 'auto', options=options)
            await manager.task
            return seen
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(asyncio.run(scenario(root, {'endCard': False})), {'seconds': 5.8, 'endCard': False})
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(asyncio.run(scenario(root, {})), {'seconds': 8.0, 'endCard': True})


class StorytellingTests(unittest.TestCase):
    BEATS = ["Japan's green light is actually blue.", 'Is it a mistake? No. One old word covered both colors.',
             'But the rules said green. So Japan chose the bluest green allowed.', 'One word changed the streets.']

    def test_a_film_never_stops_on_a_question_or_a_comment_request(self):
        from production import end_on_statement
        self.assertEqual(end_on_statement(['Water drains out.', 'So that hole is a drain. Does yours have one? Tell me in the comments.']),
                         ['Water drains out.', 'So that hole is a drain.'])
        self.assertEqual(end_on_statement(['هكذا يطفو الجليد. هل كنت تعرف؟']), ['هكذا يطفو الجليد.'])
        # A scene keeps its words even when they are only a question; other scenes are never touched.
        self.assertEqual(end_on_statement(['Why? Look.', 'What else floats?']), ['Why? Look.', 'What else floats?'])
        film = parse_design(json.dumps({**design(), 'beats': ['Ice floats.', "It's lighter. Did you know?"]}))
        self.assertEqual((film['beats'][-1], film['narration']), ("It's lighter.", "Ice floats. It's lighter."))

    def test_sentences_keep_names_and_trailing_off_together(self):
        from production import sentences
        self.assertEqual(sentences('Dr. Lee tried it. So they called it... ao. Done!'),
                         ['Dr. Lee tried it.', 'So they called it... ao.', 'Done!'])
        self.assertEqual(sentences('It is 3.5 meters wide.'), ['It is 3.5 meters wide.'])

    def test_the_question_the_answer_and_the_ending_get_their_own_delivery(self):
        from production import DELIVERY, plan_delivery
        plan = plan_delivery(self.BEATS, 'So Japan chose the bluest green allowed')
        self.assertEqual([k for k, _ in plan], ['tell', 'question', 'answer', 'tell', 'answer', 'close'])
        self.assertEqual(' '.join(t for _, t in plan), ' '.join(self.BEATS))
        self.assertEqual(plan_delivery(['One line.']), [('tell', 'One line.')])
        self.assertLess(int(DELIVERY['close'][0][:-1]), int(DELIVERY['tell'][0][:-1]))
        self.assertGreater(DELIVERY['answer'][2], DELIVERY['tell'][2])

    @staticmethod
    def narrator(calls, timed=True):
        """A free voice that takes direction: 0.3 s a word, with 0.2 s of silence before and 0.8 s after."""
        async def voice(text, selected, path, rate='-2%', pitch='+0Hz'):
            calls.append((text, rate, pitch))
            words = text.split()
            path.write_bytes(str(1.0 + 0.3 * len(words)).encode())
            if timed:
                path.with_suffix('.words.json').write_text(json.dumps([
                    {'text': w.strip('.?!'), 'start': 0.2 + 0.3 * i, 'end': 0.5 + 0.3 * i} for i, w in enumerate(words)]))
        voice.directed = True
        return voice

    def film(self, voice, takes=None):
        seen = {}

        async def scenario(root):
            async def author(_):
                return json.dumps({**design(), 'beats': self.BEATS, 'reveal': 'So Japan chose the bluest green allowed.'})

            def render(image, film, audio, seconds, output):
                seen.update(film, seconds=seconds)
                output.write_bytes(b'video')

            def join_takes(parts, output):
                if takes is not None:
                    takes.extend(parts)
                output.write_bytes(b'whole')
            manager = ProductionManager(root, author, object(), synth=voice, render=render, sound=None, join_takes=join_takes,
                                        probe=lambda p: float(p.read_text()), join=lambda parts, gap, out: out.write_bytes(b'j'))
            job = manager.start('Japan', 30, 'auto', options={'endCard': False})
            await manager.task
            self.assertEqual(manager.status(job['id'])['state'], 'ready', manager.status(job['id']).get('message'))
            self.assertFalse(list((manager.root / job['id']).glob('take-*')))
        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(root))
        return seen

    def test_scenes_and_captions_follow_the_directed_reading(self):
        from production import DELIVERY
        calls, takes = [], []
        seen = self.film(self.narrator(calls), takes)
        self.assertEqual([c[1:] for c in calls],
                         [DELIVERY[k][:2] for k in ('tell', 'question', 'answer', 'tell', 'answer', 'close')])
        self.assertEqual([c['text'] for c in seen['cues']], self.BEATS)
        self.assertEqual(len(seen['words']), sum(len(b.split()) for b in self.BEATS))
        starts = [w['start'] for w in seen['words']]
        self.assertEqual(starts, sorted(starts))
        # The captions match the joined sound: every take's first word sits just after its pause.
        clock = 0
        for (text, *_), (_, start, end, pause) in zip(calls, takes):
            clock += pause
            word = next(w for w in seen['words'] if w['start'] >= clock - 0.001)
            self.assertAlmostEqual(word['start'], clock + 0.05, places=2)
            self.assertEqual(word['text'], text.split()[0].strip('.?!'))
            clock += end - start
        # The picture holds briefly after the last word, and nothing else is said.
        self.assertAlmostEqual(seen['seconds'], seen['cues'][-1]['end'] + 0.8, places=2)

    def test_without_word_timings_the_voice_reads_as_before(self):
        calls = []
        seen = self.film(self.narrator(calls, timed=False))
        self.assertEqual([c['text'] for c in seen['cues']], self.BEATS)
        self.assertIn((' '.join(self.BEATS), '-2%', '+0Hz'), calls)

    def test_a_busy_voice_service_still_moves_to_the_next_voice(self):
        from production import VoiceUnavailable
        used = []
        good = self.narrator([])

        async def voice(text, selected, path, **how):
            used.append(selected)
            if selected == used[0]:
                raise VoiceUnavailable('busy')
            await good(text, selected, path, **how)
        voice.directed = True
        self.film(voice)
        self.assertEqual(used.count(used[0]), 1)
        self.assertEqual(len(set(used)), 2)

    def test_the_free_voice_receives_the_speed_and_pitch(self):
        import sys
        import types
        from production import neural_voice
        seen = {}

        class Communicate:
            def __init__(self, text, voice, **how):
                seen.update(how)

            async def stream(self):
                yield {'type': 'audio', 'data': b'x' * 2000}
        with tempfile.TemporaryDirectory() as root, patch.dict(sys.modules, {'edge_tts': types.SimpleNamespace(Communicate=Communicate)}):
            asyncio.run(neural_voice('Done.', 'en-US-GuyNeural', Path(root) / 'a.mp3', rate='-12%', pitch='-5Hz'))
        self.assertEqual((seen['rate'], seen['pitch']), ('-12%', '-5Hz'))
        self.assertTrue(neural_voice.directed)

    @unittest.skipUnless(__import__('shutil').which('ffmpeg'), 'needs FFmpeg')
    def test_takes_are_joined_with_exact_pauses(self):
        import subprocess
        from array import array
        from production import join_takes, media_seconds
        with tempfile.TemporaryDirectory() as root:
            tone, out = Path(root) / 'tone.mp3', Path(root) / 'out.mp3'
            # 0.5 s of silence, 1 s of sound, 0.8 s of silence: like a real recording.
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=300:duration=1:sample_rate=24000',
                            '-af', 'adelay=500:all=1,apad=pad_dur=0.8', str(tone)], check=True)
            join_takes([(tone, 0.5, 1.5, 0.0), (tone, 0.5, 1.5, 0.6)], out)
            self.assertAlmostEqual(media_seconds(out), 2.6, delta=0.1)
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(out), '-f', 's16le', '-ac', '1', '-ar', '24000', '-'],
                                 check=True, capture_output=True).stdout
            pcm = array('h', raw)

            def loud(a, b):
                return max(abs(x) for x in pcm[int(a * 24000):int(b * 24000)])
            self.assertGreater(loud(0.2, 0.8), 1000)
            self.assertLess(loud(1.1, 1.5), 200)
            self.assertGreater(loud(1.8, 2.4), 1000)


class SubscribeTests(unittest.TestCase):
    def test_youtube_description_links_to_the_subscribe_confirmation(self):
        from unittest.mock import MagicMock
        from youtube import channel_id, subscribe_line
        api = MagicMock()
        api.channels.return_value.list.return_value.execute.return_value = {'items': [{'id': 'UC' + 'a' * 22}]}
        self.assertEqual(channel_id(api), 'UC' + 'a' * 22)
        self.assertEqual(subscribe_line(channel_id(api)),
                         '🔔 Subscribe for more: https://www.youtube.com/channel/UC' + 'a' * 22 + '?sub_confirmation=1')
        self.assertTrue(subscribe_line('UC' + 'a' * 22, 'ar').startswith('🔔 اشترك'))
        api.channels.return_value.list.return_value.execute.side_effect = RuntimeError('insufficient scope')
        self.assertEqual(channel_id(api), '')
        self.assertEqual(subscribe_line(''), '')
