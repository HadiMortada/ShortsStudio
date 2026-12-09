"""Create one AI-authored film (Claude or ChatGPT) on a GitHub Actions runner, without Modal or a VPS.

The AI chosen in Settings runs with the owner's own subscription: Claude Code with the Claude
account login, or OpenAI's Codex CLI with the ChatGPT sign-in (see ai.py). The same
ProductionManager used on Modal writes the animation,
records edge-tts narration, renders with Remotion, repairs once and reviews six frames.

Generated TSX renders in a separate process that receives no secrets. With
STUDIO_RENDER_SANDBOX=netns it also runs in a network namespace with only loopback,
matching the Modal sandbox's blocked network.

Publishing is not done here: the deliver job uploads the finished film with its own secret.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ai
from claude_account import access_token  # noqa: F401  (kept for callers that patch it)
from ai_usage import UsageBlocked, require_usage
from usage_report import report_usage, refresh_usage
from film_resume import restore_request, save_request
from agent import REVIEW_UNAVAILABLE, cli_args, review_message, review_prompt, review_result, unpack_output  # noqa: E402,F401
from production import VOICES, ProductionManager, RenderFailure, parse_design  # noqa: E402
from content import avoid_list, find as blocked_in, rules_text  # noqa: E402
from slots import publish_at  # noqa: E402

DELIVERABLES = ('video.mp4', 'video.png', 'design.json', 'sources.json', 'topic.json',
                'quality.json', 'research.json', 'status.json')


DESIGN_FIELDS = ('title', 'direction', 'language', 'narration', 'source', 'description', 'sources', 'assets',
                 'beats', 'youtube', 'cta')


def saved_film(folder):
    """The film Claude already wrote in an earlier try at this post time: (design, topic) or None.
    A retry reuses it, so only the steps that failed (voice, render) run again and Claude is not used."""
    if not folder:
        return None
    try:
        design = json.loads((Path(folder) / 'design.json').read_text(encoding='utf-8'))
        design = {k: design[k] for k in DESIGN_FIELDS if k in design}
        parse_design(json.dumps(design))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    try:
        topic = json.loads((Path(folder) / 'topic.json').read_text(encoding='utf-8'))
        topic = topic if isinstance(topic, dict) and str(topic.get('brief', '')).strip() else None
    except (OSError, ValueError):
        topic = None
    return design, topic


class SavedAuthor:
    """Answers with the saved film instead of asking Claude."""
    failure, audit = '', {}

    def __init__(self, design):
        self.text = json.dumps(design, ensure_ascii=False)

    async def __call__(self, prompt):
        return self.text


def job_id_for(seed):
    """Stable per workflow run, so re-running the deliver job finds the same upload receipt."""
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


async def run_process(args, *, env, stdin=None, timeout=180, cwd=None):
    process = await asyncio.create_subprocess_exec(
        *args, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out, err = await asyncio.wait_for(process.communicate(stdin.encode() if stdin else None), timeout)
        return process.returncode, out.decode(errors='replace'), err.decode(errors='replace')
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def claude_env(home, source=None):
    """Only what Claude Code needs: never the GitHub token, YouTube credentials or API keys."""
    return ai.ENGINES['claude'].env(home, source)


def ai_env(home, source=None, engine=None):
    """Only what the chosen AI's CLI needs (its own short-lived sign-in), nothing else."""
    return (engine or ai.engine(source)).env(home, source)


LIMIT_SIGNS = ('usage limit', 'limit reached', 'rate limit', 'rate_limit', 'quota', 'too many requests', '429',
               'usage_limit_reached')
SIGNIN_SIGNS = ('oauth', 'unauthorized', '401', 'authentication', 'invalid api key', 'invalid bearer', 'log in',
                'login', 'expired', 'revoked', 'credential', 'not logged')


def claude_issue(text):
    """'limit' (usage limit; resets by itself), 'signin' (token expired or revoked) or ''."""
    text = (text or '').lower()
    if any(sign in text for sign in LIMIT_SIGNS):
        return 'limit'
    if any(sign in text for sign in SIGNIN_SIGNS):
        return 'signin'
    return ''


# Time Claude may spend: one answer, and the whole film (topic, design and any repairs together).
# A try that runs out of time is marked 'timeout', so the retry never repeats it the same way.
CALL_LIMIT = 25 * 60
FILM_BUDGET = 40 * 60
PROGRESS_EVERY = 60


async def stream_process(args, *, env, stdin=None, timeout=CALL_LIMIT, cwd=None, every=PROGRESS_EVERY):
    """Runs the AI's CLI and logs what it is doing about once a minute (web searches, writing), so a
    slow film shows where the time went. Same result as run_process; raises TimeoutError at the limit."""
    who = ai.engine_for(args[0] if args else '').name
    process = await asyncio.create_subprocess_exec(
        *args, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=32 * 1024 * 1024)
    lines, seen = [], {'searches': 0, 'pages': 0, 'written': 0, 'thinking': 0}
    started = last = time.monotonic()

    def note(line):
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        item = message.get('item') if isinstance(message.get('item'), dict) else None
        if message.get('type') == 'item.completed' and item:
            # Codex (ChatGPT) events
            kind = item.get('type')
            if kind == 'web_search':
                seen['searches'] += 1
            elif kind == 'agent_message':
                seen['written'] += len(item.get('text') or '')
            elif kind == 'reasoning':
                seen['thinking'] += len(item.get('text') or '')
            return
        if message.get('type') != 'assistant':
            return
        for block in message.get('message', {}).get('content', []) or []:
            kind = block.get('type') if isinstance(block, dict) else ''
            if kind == 'tool_use':
                seen['searches' if block.get('name') == 'WebSearch' else 'pages'] += 1
            elif kind == 'text':
                seen['written'] += len(block.get('text') or '')
            elif kind == 'thinking':
                seen['thinking'] += len(block.get('thinking') or '')

    async def read_out():
        nonlocal last
        while True:
            line = await process.stdout.readline()
            if not line:
                return
            text = line.decode(errors='replace')
            lines.append(text)
            note(text)
            if time.monotonic() - last >= every:
                last = time.monotonic()
                print(f'{who} is working ({int(last - started) // 60} min): {seen["searches"]} web searches, '
                      f'{seen["pages"]} pages read, {seen["thinking"]:,} characters of planning, '
                      f'{seen["written"]:,} characters written', file=sys.stderr, flush=True)

    async def talk():
        if stdin:
            process.stdin.write(stdin.encode())
            await process.stdin.drain()
        process.stdin.close()
        _, err = await asyncio.gather(read_out(), process.stderr.read())
        await process.wait()
        return err

    try:
        err = await asyncio.wait_for(talk(), timeout)
        return process.returncode, ''.join(lines), err.decode(errors='replace')
    except asyncio.TimeoutError:
        print(f'{who} was stopped after {int(time.monotonic() - started) // 60} minutes: {seen["searches"]} web '
              f'searches, {seen["pages"]} pages read, {seen["thinking"]:,} characters of planning, '
              f'{seen["written"]:,} characters written', file=sys.stderr, flush=True)
        raise
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def make_author(binary, env, research, run=stream_process, timeout=CALL_LIMIT, budget=FILM_BUDGET, effort='high',
                clock=time.monotonic):
    engine = ai.engine_for(binary)
    who = engine.name

    async def author(prompt):
        if author.started is None:
            author.started = clock()
        left = budget - (clock() - author.started)
        if left < 60:
            author.failure = 'timeout'
            raise asyncio.TimeoutError()
        try:
            code, out, err = await run(engine.args(binary, research, effort), env=env, stdin=prompt,
                                       timeout=min(timeout, left))
        except asyncio.TimeoutError:
            author.failure = 'timeout'
            raise
        try:
            if code:
                raise RuntimeError('exit ' + str(code))
            result, author.audit = engine.unpack(out)
            return result
        except RuntimeError:
            author.failure = claude_issue(out[-4000:] + '\n' + err[-4000:]) or author.failure
            print(who + ' did not finish (' + (author.failure or 'unknown reason') + ')', err[-1500:],
                  file=sys.stderr)
            if author.failure == 'signin':
                raise RuntimeError(who + ' sign-in expired or was revoked. Renew it from the Shorts Studio page.') from None
            if author.failure == 'limit':
                raise RuntimeError(who + ' usage limit reached. It resets automatically.') from None
            if engine.key == 'chatgpt':
                raise RuntimeError('ChatGPT could not create the film. Check your ChatGPT sign-in (Account) '
                                   'and your subscription usage limits.') from None
            raise RuntimeError('Claude could not create the film. Check the CLAUDE_CODE_OAUTH_TOKEN '
                               'secret and your subscription usage limits.') from None
    author.audit, author.failure, author.started = {}, '', None
    author.key, author.ai_name, author.model_label = engine.key, who, engine.model_label
    return author


def earlier_timeout(folder):
    """True when an earlier try of this film ran out of Claude time (its delivery.json says so).
    The workflow puts the earlier tries' delivery files in <previous>/tries/; Continue puts it in <previous>."""
    if not folder:
        return False
    folder = Path(folder)
    for path in [folder / 'delivery.json', *sorted((folder / 'tries').glob('*.json'))]:
        try:
            if json.loads(path.read_text(encoding='utf-8')).get('claudeIssue') == 'timeout':
                return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


def make_studier(binary, env, run=run_process):
    """Ask the chosen AI one question about pictures (the study of the most-viewed Shorts); text only, no web."""
    engine = ai.engine_for(binary)

    async def ask(prompt, images):
        args, stdin = engine.question(binary, prompt, images=images, research='off', effort='medium',
                                      workdir=env.get('HOME') or tempfile.gettempdir())
        code, out, _ = await run(args, env=env, stdin=stdin, timeout=240)
        if code:
            raise RuntimeError(f'{engine.name} could not answer (exit {code})')
        result, _ = engine.unpack(out)
        return result
    ask.ai_name = engine.name
    return ask


def make_review(binary, env, run=run_process):
    engine = ai.engine_for(binary)

    async def review(design, contact_sheet):
        try:
            args, stdin = engine.question(binary, review_prompt(design), images=[Path(contact_sheet).read_bytes()],
                                          research='off', workdir=env.get('HOME') or tempfile.gettempdir())
            code, out, _ = await run(args, env=env, stdin=stdin, timeout=300)
        except Exception:
            return dict(REVIEW_UNAVAILABLE)
        # A failed reviewer must never approve unattended publication.
        return dict(REVIEW_UNAVAILABLE) if code else review_result(out, engine.unpack)
    return review


class LocalRenderer:
    """Runs render/render.mjs from a directory holding the pinned Remotion node_modules."""

    def __init__(self, workdir, sandbox='', timeout=1200, source=None):
        self.workdir = Path(workdir).resolve()
        self.sandbox, self.timeout = sandbox, timeout
        self.source = os.environ if source is None else source
        if not (self.workdir / 'runner' / 'render.mjs').is_file():
            raise RuntimeError('Renderer is not prepared: ' + str(self.workdir / 'runner' / 'render.mjs'))

    def environment(self, job):
        env = {k: self.source[k] for k in ('PATH', 'LANG', 'LC_ALL', 'TZ') if k in self.source}
        env.update(HOME=str(job.parent / 'home'), STUDIO_RENDER_ROOT=str(job),
                   STUDIO_CHROMIUM=self.source.get('STUDIO_CHROMIUM', ''), NO_COLOR='1')
        return env

    def command(self, job, env):
        node = shutil.which('node', path=env.get('PATH')) or 'node'
        script = str(self.workdir / 'runner' / 'render.mjs')
        if self.sandbox != 'netns':
            return [node, script], env
        settings = job.parent / 'isolated-env.json'
        settings.write_text(json.dumps(env))
        wrapper = ['unshare', '--net', '--', sys.executable, '-I', str(HERE / 'isolate.py'),
                   str(os.getuid()), str(os.getgid()), str(settings), node, script]
        return (wrapper if os.geteuid() == 0 else ['sudo', '-n'] + wrapper), {'PATH': env.get('PATH', '')}

    def __call__(self, image, design, audio, seconds, destination):
        import subprocess
        job = self.workdir / 'job'
        shutil.rmtree(job, ignore_errors=True)
        (job / 'public').mkdir(parents=True)
        (self.workdir / 'home').mkdir(exist_ok=True)
        (job / 'Video.tsx').write_text(design['source'], encoding='utf-8')
        shutil.copyfile(audio, job / 'public' / 'narration.mp3')
        assets = Path(destination).parent / 'assets'
        if assets.is_dir():
            (job / 'public' / 'assets').mkdir()
            for asset in assets.iterdir():
                if asset.is_file() and re.fullmatch(r'[a-zA-Z0-9_]+\.(?:png|mp4)', asset.name):
                    shutil.copyfile(asset, job / 'public' / 'assets' / asset.name)
        from production import render_config
        (job / 'config.json').write_text(json.dumps(render_config(design, seconds)))
        args, env = self.command(job, self.environment(job))
        try:
            done = subprocess.run(args, env=env, cwd=self.workdir, capture_output=True,
                                  text=True, errors='replace', timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise RenderFailure('Rendering exceeded the time limit') from None
        if done.returncode != 0:
            raise RenderFailure((done.stderr or done.stdout or 'Renderer did not complete')[-5000:])
        video = job / 'video.mp4'
        if not video.is_file() or not 1000 < video.stat().st_size < 150_000_000:
            raise RenderFailure('Rendered video size is invalid')
        destination = Path(destination)
        shutil.copyfile(video, destination)
        shutil.copyfile(job / 'preview.png', destination.with_suffix('.png'))
        shutil.copyfile(job / 'metrics.json', destination.with_suffix('.metrics.json'))
        shutil.copyfile(job / 'review.png', destination.parent / 'review.png')


class HistoryStore:
    """The Automation store, backed by a JSON list committed to the repository."""

    def __init__(self, entries):
        self.data = {'history': list(entries)}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def __setitem__(self, key, value):
        self.data[key] = value


def autopilot_request(config_path, history_path, scheduled, now=None, slot=''):
    """Returns (brief, seconds, voice, options, store) or a skip reason string."""
    from zoneinfo import ZoneInfo
    from autonomy import Automation, Schedule
    from slots import split_slot, topic_settings
    try:
        raw = json.loads(Path(config_path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return 'No autopilot settings file; nothing to create.'
    # A post time names its topic ("…#science"): use that topic's subject, voice and accounts.
    merged = topic_settings(raw, split_slot(slot)[1])
    if merged is None:
        return 'That autopilot topic was removed; nothing to create.'
    merged.pop('name', None)
    # The page saves more settings than a film needs (connectors, and whatever is added later).
    # Keep only what the schedule knows, so a new page setting never stops autopilot.
    unknown = sorted(set(merged) - set(Schedule.model_fields))
    if unknown:
        print('Autopilot ignores these settings here:', ', '.join(unknown), file=sys.stderr)
    config = Schedule.model_validate({k: v for k, v in merged.items() if k in Schedule.model_fields})
    if (scheduled or slot) and not config.enabled:
        return 'Autopilot is disabled in ' + str(config_path) + '.'
    if not config.domain.strip():
        raise RuntimeError('Set "domain" in ' + str(config_path) + ' before running autopilot.')
    if config.voice not in VOICES:
        raise RuntimeError('Select a supported narrator in ' + str(config_path) + '.')
    moment = datetime.fromtimestamp(now if now is not None else time.time(), timezone.utc)
    if scheduled and moment.astimezone(ZoneInfo(config.timezone)).weekday() not in config.days:
        return 'Today is not a selected autopilot day.'
    try:
        history = json.loads(Path(history_path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        history = []
    if not isinstance(history, list):
        raise RuntimeError('Autopilot history must be a JSON list.')
    store = HistoryStore(history)
    settings = config.model_dump()
    settings.pop('resources', None)  # Reference folders live on the Modal service only.
    options = {'research': 'auto', 'autonomous': settings, 'publish': config.publish, 'privacy': config.privacy,
               'writer': config.writer, 'slot': slot, 'instagram': list(config.instagram), 'youtube': config.youtube}
    return config.domain, config.seconds, config.voice, options, Automation(store)


def load_views(path):
    """The most-viewed Shorts for this topic, saved by the workflow step before this one (or None)."""
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('top'), list) and data['top'] else None


def lane_ideas(path, avoid=(), lane=None, first_lane=''):
    """The Up next list (of one autopilot topic when lane is given), in order, without ideas that
    touch the owner's never list. Ideas without a lane belong to the first topic."""
    try:
        ideas = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    out = []
    for idea in ideas if isinstance(ideas, list) else []:
        if lane is not None and isinstance(idea, dict) and (idea.get('lane') or first_lane) != lane:
            continue
        if isinstance(idea, dict) and str(idea.get('topic', '')).strip() \
                and not blocked_in({k: idea.get(k) for k in ('topic', 'angle', 'brief')}, avoid):
            out.append(idea)
    return out


def next_idea(path, avoid=(), lane=None, first_lane=''):
    """The top idea of the Up next list."""
    return (lane_ideas(path, avoid, lane, first_lane) or [None])[0]


async def choose_idea(chooser, pool, settings, views=None, numbers=None, brief='', writers=(), lessons=None):
    """Before a film, the AI chosen in Settings (Claude or ChatGPT) studies the channel's latest numbers
    and the most-viewed Shorts: it names the recent films' mistakes and the fixes for this film, picks
    the Up next idea most likely to get views and the weak ones to delete, or says what kind of topic to
    research instead. The free backup writer does it when that AI cannot. None when there is no
    evidence or nobody could answer; the film is then made as before."""
    from analytics import clean_review, evidence_text, idea_review_prompt
    from agent import json_result
    evidence = evidence_text(**({'path': lessons} if lessons else {}), views=views, numbers=numbers)
    if not evidence.strip():
        print('No analytics or view data yet: the film is made as planned.', file=sys.stderr, flush=True)
        return None
    prompt = idea_review_prompt(pool, evidence, settings, brief)
    if chooser is not None:
        try:
            review = clean_review(json_result(await chooser(prompt)), pool)
            return {**review, 'by': getattr(chooser, 'ai_name', 'Claude')}
        except Exception as error:
            print(getattr(chooser, 'ai_name', 'The AI') + ' could not study the numbers:', str(error)[:200], file=sys.stderr, flush=True)
    if writers:
        from backup import WriterUnavailable, ask
        try:
            review, who = await asyncio.to_thread(ask, writers, prompt, lambda raw: clean_review(raw, pool))
            return {**review, 'by': 'the free backup writer'}
        except (WriterUnavailable, Exception) as error:
            print('The backup writer could not study the numbers either:', str(error)[:200], file=sys.stderr, flush=True)
    return None


def load_numbers(path):
    """The channel's latest numbers, read by the workflow step before this one (or None)."""
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('rows'), list) and data['rows'] else None


def report_review(review):
    for line in review.get('mistakes', []):
        print('Mistake in recent films: ' + line, file=sys.stderr, flush=True)
    for line in review.get('fixes', []):
        print('Fix for this film: ' + line, file=sys.stderr, flush=True)
    for gone in review.get('removed', []):
        print(f'Removing weak idea "{gone["topic"]}": {gone["why"]}', file=sys.stderr, flush=True)


def summary_lines(state, design, quality, delivery):
    writer = ai.NAMES.get(delivery.get('writer')) or 'Free backup — ' + (delivery.get('writerDetail') or '')
    lines = ['## ' + (design.get('title') or 'Shorts Studio film'), '',
             '**State:** ' + str(state.get('state', 'unknown')) + ' — ' + state.get('message', ''),
             '**Written by:** ' + writer]
    if delivery.get('fallbackReason'):
        lines.append('**Why the backup was used:** ' + delivery['fallbackReason'])
    winners = delivery.get('study') or {}
    if winners.get('blueprint'):
        lines.append(f'**How the most-viewed Shorts on this subject are made ({winners.get("by") or "the AI"} studied '
                     f'{len(winners.get("studied") or [])}):**')
        lines += ['- ' + x for x in winners.get('findings') or []]
        lines += ['- Our film: ' + x for x in winners['blueprint']]
    review = delivery.get('review') or {}
    if review.get('mistakes') or review.get('fixes'):
        lines.append(f'**Before this film, {review.get("by") or "the AI"} studied the latest numbers:**')
        lines += ['- Mistake: ' + x for x in review.get('mistakes') or []]
        lines += ['- Fix: ' + x for x in review.get('fixes') or []]
    if quality:
        lines.append('**Visual check:** ' + ('passed' if quality.get('passed') else 'needs attention')
                     + ' (' + quality.get('method', '') + ')')
        lines += ['- ' + x for x in quality.get('issues', [])]
    if delivery.get('publish'):
        lines.append('**YouTube:** ' + ('will upload as ' + delivery['privacy'] if delivery['qualityPassed']
                     else 'held — preview the film and publish manually'))
    elif delivery.get('heldReason'):
        lines.append('**YouTube:** ' + delivery['heldReason'])
    lines.append('')
    lines.append('Watch it in your Shorts Studio page, or download the MP4 from this run\'s **Artifacts**.')
    return '\n'.join(lines) + '\n'


async def produce(root, author, review, render, brief, seconds, voice, job_id, options, automation, out, overrides):
    for name in DELIVERABLES:
        (out / name).unlink(missing_ok=True)
    # Uploading is the deliver job's responsibility, so the manager never publishes here.
    manager = ProductionManager(root, author, None, render=render, review=review,
                                automation=automation, **overrides)
    manager.start(brief, seconds, voice, job_id=job_id, options={**options, 'publish': False})
    folder = manager.root / job_id
    async def checkpoint():
        while True:
            # Keep small completed stages outside the temporary production tree,
            # so a runner timeout can still upload the design and researched topic.
            for name in DELIVERABLES:
                source = folder / name
                if name.endswith('.json') and source.is_file():
                    try:
                        value = json.loads(source.read_text(encoding='utf-8'))
                        temp = out / (name + '.tmp')
                        temp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
                        temp.replace(out / name)
                    except (OSError, ValueError):
                        pass
            await asyncio.sleep(2)
    snapshot = asyncio.create_task(checkpoint())
    try:
        await manager.task
    finally:
        snapshot.cancel()
        await asyncio.gather(snapshot, return_exceptions=True)
    for name in DELIVERABLES:
        if (folder / name).is_file():
            shutil.copyfile(folder / name, out / name)
    return manager.status(job_id)


async def create(args, *, author, review, render, writers=None, now=None, chooser=None, studier=None, **overrides):
    """The chosen AI (Claude or ChatGPT) first; the free backup writer takes over whenever it cannot finish.
    overrides (synth, probe) are passed to ProductionManager; tests replace narration."""
    from backup import BackupAuthor, WriterUnavailable, choose_topic, writers_from_env
    chosen = ai.ENGINES.get(getattr(author, 'key', None)) or ai.engine()
    who = chosen.name
    writers = writers_from_env() if writers is None else writers
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    restore_request(args)
    automation = idea = settings = saved = None
    removed, picked_why, study = [], '', None
    numbers = load_numbers(getattr(args, 'numbers', ''))
    # The weekly lessons sit next to the autopilot settings (shorts-studio/autopilot/lessons.json).
    lessons_path = Path(args.autopilot).parent / 'lessons.json'
    if args.brief.strip():
        brief, seconds, voice = args.brief.strip(), args.seconds, args.voice
        options = {'research': args.research, 'publish': args.publish, 'privacy': args.privacy,
                   'instagram': [x for x in args.instagram.split(',') if x.strip().isdigit()][:10],
                   'youtube': args.youtube if re.fullmatch(r'UC[\w-]{22}', args.youtube or '') else ''}
    else:
        request = autopilot_request(args.autopilot, args.history, args.scheduled, now=now, slot=args.slot)
        if isinstance(request, str):
            (out / 'delivery.json').write_text(json.dumps({'state': 'skipped', 'message': request}))
            return {'state': 'skipped', 'message': request}
        brief, seconds, voice, options, automation = request
        views = load_views(getattr(args, 'views', ''))
        if views:
            options['viewData'] = views
        from slots import split_slot, topics_of
        try:
            studio_raw = json.loads(Path(args.autopilot).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            studio_raw = {}
        avoid = avoid_list(studio_raw)
        lanes = topics_of(studio_raw)
        pool = lane_ideas(args.ideas, avoid, lane=split_slot(args.slot)[1] if lanes[0][0] else None, first_lane=lanes[0][0])
        idea = pool[0] if pool else None
        saved = saved_film(args.previous) if args.slot and args.writer != 'backup' else None
        if saved and saved[1]:
            # The first try at this post time already chose its idea: keep that one.
            idea = next((x for x in pool if x.get('topic') == saved[1].get('topic')), None)
        elif saved:
            # The saved film did not record its topic: it is about its own title, not the top idea.
            idea = None
        elif not saved:
            # Before making the film, the AI studies the latest numbers: it names the mistakes and fixes,
            # picks the idea most likely to get views, deletes the ones people are not interested in,
            # or decides to research a different kind of topic.
            listed = [x for x in pool if x.get('id')]
            study = await choose_idea(None if (options.get('writer') or args.writer) == 'backup' else chooser,
                                      listed, options.get('autonomous') or {}, options.get('viewData'), numbers, writers=writers,
                                      lessons=lessons_path)
            if study:
                idea, removed, picked_why = study['idea'], study['removed'], study['why']
                report_review(study)
                print(('Chose "' + idea['topic'] + '"' if idea else 'Researching a fresh topic'
                       + (' (' + study['direction'] + ')' if study.get('direction') else ''))
                      + (': ' + picked_why if picked_why else ''), file=sys.stderr, flush=True)
        if idea:
            # The owner's "Up next" list: make the chosen idea instead of researching a new topic.
            topic = {'topic': idea['topic'], 'angle': idea.get('angle', ''), 'brief': idea.get('brief') or idea['topic'],
                     'reason': picked_why or idea.get('reason') or 'From your Up next list', 'evidence': idea.get('evidence', [])}
            brief = topic['brief']
        if saved:
            if not idea:
                design_s, topic_s = saved
                topic = topic_s or {'topic': design_s['title'], 'angle': '', 'brief': design_s['title'],
                                    'reason': 'Chosen by ' + who + ' in the first try at this post time', 'evidence': []}
            brief = topic['brief']
            print(f'Reusing the film {who} wrote in the first try at this post time; {who} is not used.',
                  file=sys.stderr, flush=True)
    if voice not in VOICES:
        raise RuntimeError('Select a supported narrator')
    if not 15 <= seconds <= 60:
        raise RuntimeError('Choose a film length from 15 to 60 seconds')
    if options['privacy'] not in ('private', 'unlisted', 'public'):
        raise RuntimeError('Invalid YouTube visibility')
    save_request(out, vars(args))
    if args.brief.strip() and numbers and not getattr(args, 'resume', False):
        # A film the owner asked for: the topic stays theirs; the latest numbers give the fixes for making it.
        # (Without fresh numbers the weekly lessons already reach the writer: no extra AI call.)
        study = await choose_idea(None if args.writer == 'backup' else chooser, [], {}, None, numbers,
                                  brief=brief, writers=writers, lessons=lessons_path)
        if study:
            report_review(study)
    if getattr(args, 'resume', False):
        saved = saved_film(args.previous)
        if saved:
            idea = None
            topic = saved[1]
            brief = (topic or {}).get('brief', brief)
            options.pop('autonomous', None)
    try:
        studio = json.loads(Path(args.autopilot).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        studio = {}
    options['captions'] = bool(studio.get('captions', True)) if isinstance(studio, dict) else True
    options['endCard'] = bool(studio.get('endCard', True)) if isinstance(studio, dict) else True
    options['sound'] = bool(studio.get('sound', True)) if isinstance(studio, dict) else True
    options['avoid'] = avoid_list(studio)
    from analytics import lessons_block, review_block
    options['lessons'] = (review_block(study, study.get('by', 'The AI')) if study else '') + lessons_block(lessons_path)
    # How the most-viewed Shorts on this subject are made: the AI studies their previews and numbers,
    # and the writer makes this film the same way (format only, never their content).
    blueprint = None
    winners_seen = options.get('viewData') or load_views(getattr(args, 'views', ''))
    if studier is not None and winners_seen and not saved and not getattr(args, 'resume', False):
        from study import study_block, study_winners
        subject = (idea or {}).get('topic') or (options.get('autonomous') or {}).get('domain') or brief
        with tempfile.TemporaryDirectory(prefix='study-') as workdir:
            blueprint = await study_winners(studier, winners_seen, str(subject)[:200], workdir)
        if blueprint:
            blueprint['by'] = getattr(studier, 'ai_name', 'The AI')
            for line in blueprint['findings']:
                print('The winners: ' + line, file=sys.stderr, flush=True)
            for line in blueprint['blueprint']:
                print('Blueprint: ' + line, file=sys.stderr, flush=True)
            options['lessons'] = study_block(blueprint, blueprint['by']) + options['lessons']
    settings = options.get('autonomous') or {}
    if idea or saved:
        options = {k: v for k, v in options.items() if k != 'autonomous'}
    writer = options.pop('writer', None) or args.writer
    slot = options.pop('slot', '') or ''
    instagram = options.pop('instagram', None) or []
    channel = options.pop('youtube', None) or ''
    if saved:
        author, review = SavedAuthor(saved[0]), None
        author.key, author.ai_name, author.model_label = chosen.key, chosen.name, chosen.model_label
    # An earlier try of this film ran out of Claude time: never repeat that expensive try as it was.
    # Auto uses the free backup writer; Claude only gets one quicker try (main() lowers the effort).
    slow_note = ''
    if not saved and earlier_timeout(getattr(args, 'previous', '')):
        if writer == 'auto':
            writer = 'backup'
            slow_note = who + ' ran out of time on the first try, so this try used the free backup writer instead.'
        else:
            print(f'The first try ran out of {who} time; this try uses a quicker setting.', file=sys.stderr, flush=True)
    if writer == 'claude' and author is None:
        # "claude" is the saved value of "the AI only, never the backup", whichever AI is chosen.
        message = (f'{who} is not connected, and this film was set to {who} only. Open your Shorts Studio page, '
                   f'go to Account and tap Sign in with {who}.')
        (out / 'delivery.json').write_text(json.dumps({'state': 'failed', 'message': message, 'claudeIssue': 'signin'}))
        return {'state': 'failed', 'message': message, 'claudeIssue': 'signin'}
    # Every writer and saved-film retry obeys the same account limits. This is
    # outside Claude's fallback handler: a blocked preflight must not make a backup film.
    try:
        usage = await asyncio.to_thread(require_usage, limits=studio)
    except UsageBlocked as error:
        await asyncio.to_thread(report_usage, error.usage, str(error) if not error.usage else '')
        result = {'state': 'failed', 'message': str(error), 'claudeIssue': 'usage',
                  'usage': error.usage, 'publish': False, 'instagram': []}
        (out / 'delivery.json').write_text(json.dumps(result))
        return result
    await asyncio.to_thread(report_usage, usage)
    job_id = job_id_for(args.seed)
    used, detail, fallback, state, issue = None, '', slow_note, {}, ''
    topic = topic if idea or saved else None
    with tempfile.TemporaryDirectory(prefix='studio-') as root:
        common = dict(render=render, seconds=seconds, voice=voice, job_id=job_id, out=out, overrides=overrides)
        if author is not None and (saved or writer in ('auto', 'claude')):
            state = await produce(Path(root) / chosen.key, author, review, brief=brief, options=options,
                                  automation=automation, **common)
            used = chosen.key
            if saved:
                detail = 'reused saved film design'
                if writer == 'backup':
                    used = 'backup'
            issue = getattr(author, 'failure', '') if state.get('state') != 'ready' else ''
            if state.get('state') != 'ready' and writer == 'auto':
                fallback = who + ' could not finish: ' + state.get('message', 'unknown error')
        elif writer == 'auto':
            fallback = 'The ' + who + ' sign-in is not configured.'
            issue = 'signin'
        if writer == 'backup' or fallback:
            print('Using the free backup writer. ' + fallback, file=sys.stderr, flush=True)
            backup_brief = brief
            if automation is not None and not (idea or saved):
                try:
                    topic, _ = await asyncio.to_thread(choose_topic, writers, options['autonomous'], automation.history(),
                                                        options['avoid'], options.get('viewData'))
                    backup_brief = topic['brief']
                except WriterUnavailable:
                    state = {'state': 'failed', 'message': 'No writer was available to choose a topic today. '
                             'Autopilot will try again at the next scheduled time.'}
            if automation is None or topic:
                author_b = BackupAuthor(backup_brief, seconds, writers, allow_brief_plan=automation is None,
                                        rules=rules_text(options['avoid']))
                state = await produce(Path(root) / 'backup', author_b, None, brief=backup_brief,
                                      options={k: v for k, v in options.items() if k != 'autonomous'},
                                      automation=None, **common)
                used, detail = 'backup', author_b.writer or ''
                if state.get('state') == 'ready':
                    state['quality'] = {'passed': True, 'issues': [],
                                        'method': 'Template film from the backup writer; render validated'}
                    if topic and not (idea or saved):
                        (out / 'topic.json').write_text(json.dumps(topic, ensure_ascii=False))
                        automation.remember({'jobId': job_id, **topic, 'reason': 'Chosen by the backup writer '
                            'without live research', 'evidence': [], 'createdAt': time.time(), 'state': 'ready',
                            'writer': 'backup'})
    design = json.loads((out / 'design.json').read_text()) if (out / 'design.json').is_file() else {}
    quality = state.get('quality') or {}
    ready = state.get('state') == 'ready' and (out / 'video.mp4').is_file()
    publish, held = bool(options.get('publish')) and ready, ''
    if publish and used == 'backup' and automation is not None and not settings.get('publishBackup'):
        publish, held = False, 'not uploaded automatically: backup films need "publishBackup": true in autopilot settings.'
    # Instagram follows the same rules as YouTube: only finished films that passed the review, and
    # autopilot films by the backup writer only when "Also post backup films" is on.
    reel = ready and bool(quality.get('passed')) and not (used == 'backup' and automation is not None and not settings.get('publishBackup'))
    instagram = instagram if reel else []
    delivery = {'state': state.get('state'), 'jobId': job_id, 'message': state.get('message', ''),
                'publish': publish, 'privacy': options['privacy'], 'heldReason': held,
                'qualityPassed': bool(quality.get('passed')), 'autonomous': automation is not None,
                'usage': usage, 'writer': used, 'writerDetail': detail, 'fallbackReason': fallback, 'claudeIssue': issue,
                'title': design.get('title', ''), 'description': design.get('description', ''),
                'seconds': state.get('seconds'), 'brief': (topic or {}).get('brief', brief)[:400],
                'createdAt': int(time.time()), 'slot': slot, 'ideaId': (idea or {}).get('id') if ready else None,
                'instagram': instagram, 'youtubeChannel': channel,
                'ideasRemoved': removed, 'ideaChoice': picked_why if idea else '',
                'review': {k: study.get(k) for k in ('by', 'mistakes', 'fixes', 'direction')} if study else None,
                'study': {k: blueprint.get(k) for k in ('by', 'findings', 'blueprint', 'titleExample', 'studied')} if blueprint else None,
                'spend': overrides['connectors'].summary() if overrides.get('connectors') else {},
                'instagramAt': publish_at(slot, datetime.fromtimestamp(now, timezone.utc) if now else None) if instagram else None,
                # YouTube publishes a private upload at this time; only public posts are scheduled.
                'publishAt': publish_at(slot, datetime.fromtimestamp(now, timezone.utc) if now else None)
                             if publish and options['privacy'] == 'public' else None}
    if automation is not None and (idea or saved) and ready:
        automation.remember({'jobId': job_id, **topic, 'createdAt': time.time(), 'state': 'ready', 'writer': used})
        (out / 'topic.json').write_text(json.dumps(topic, ensure_ascii=False))
    elif automation is not None and idea and topic and not (out / 'topic.json').exists():
        # The film did not finish: keep which idea it was, so a retry that reuses its saved design
        # posts it as that idea (and takes the right one off Up next).
        (out / 'topic.json').write_text(json.dumps(topic, ensure_ascii=False))
    if automation is not None:
        entries = automation.history()
        if slot and ready:
            # Claim the post time so the hourly check never makes it twice.
            entries = [{**x, 'slot': slot} if x.get('jobId') == job_id else x for x in entries]
            if not any(x.get('jobId') == job_id for x in entries):
                entries.append({'jobId': job_id, 'slot': slot, 'createdAt': time.time(), 'state': 'ready', 'writer': used})
            automation.store['history'] = entries[-90:]
        (out / 'history.json').write_text(json.dumps(automation.history(), ensure_ascii=False, indent=1))
    (out / 'delivery.json').write_text(json.dumps(delivery, ensure_ascii=False))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write(summary_lines(state, design, quality, delivery))
    return delivery


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--brief', default='', help='Creative brief; empty uses the autopilot settings')
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--voice', default='auto')
    parser.add_argument('--research', choices=('auto', 'off'), default='auto')
    parser.add_argument('--writer', choices=('auto', 'claude', 'backup'), default='auto',
                        help='auto: Claude, then the free backup if Claude cannot finish')
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--privacy', default='private')
    parser.add_argument('--autopilot', default='shorts-studio/autopilot/settings.json')
    parser.add_argument('--history', default='shorts-studio/autopilot/history.json')
    parser.add_argument('--scheduled', action='store_true', help='Honor "enabled" and "days"')
    parser.add_argument('--slot', default='', help='Post time chosen by the hourly autopilot check (ISO)')
    parser.add_argument('--youtube', default='', help='YouTube channel id to post to (empty = the default channel)')
    parser.add_argument('--instagram', default='', help='Instagram account IDs (comma separated) to post the film to as a Reel')
    parser.add_argument('--previous', default='', help="An earlier failed try's film files, reused instead of Claude")
    parser.add_argument('--resume', action='store_true', help='Continue a failed film using its saved request and design')
    parser.add_argument('--ideas', default='shorts-studio/autopilot/ideas.json', help='The Up next topic list')
    parser.add_argument('--views', default='', help="The topic's most-viewed Shorts (JSON from trends.py)")
    parser.add_argument('--numbers', default='', help="The channel's latest film numbers (JSON from analytics.py --snapshot)")
    parser.add_argument('--renderer', required=True, help='Directory with node_modules and runner/render.mjs')
    parser.add_argument('--out', required=True)
    parser.add_argument('--seed', default='', help='Unique run identifier (GitHub run ID)')
    args = parser.parse_args(argv)
    if not args.seed:
        args.seed = os.environ.get('GITHUB_REPOSITORY', 'local') + ':' + os.environ.get('GITHUB_RUN_ID', str(time.time()))
    return args


def main(argv=None):
    args = parse_args(argv)
    restore_request(args)
    engine = ai.engine()
    binary = shutil.which(engine.binary)
    signed_in = engine.signed_in(os.environ)
    print('Writing with ' + engine.name + ('' if signed_in and binary else ' (not connected: the free backup is used)'),
          file=sys.stderr, flush=True)
    render = LocalRenderer(args.renderer, sandbox=os.environ.get('STUDIO_RENDER_SANDBOX', ''))
    with tempfile.TemporaryDirectory(prefix=engine.key + '-home-') as home:
        author = review = chooser = studier = None
        if args.writer != 'backup' and signed_in and binary:
            env = engine.env(home)
            # Autopilot topic selection always needs live web research.
            research = args.research if args.brief.strip() else 'auto'
            # A retry after the AI ran out of time thinks less, so it finishes sooner and uses less.
            effort = 'medium' if earlier_timeout(args.previous) else 'high'
            author, review = make_author(binary, env, research, effort=effort), make_review(binary, env)
            # A short, separate call for choosing the idea, so it can never use the film's time.
            chooser = make_author(binary, env, 'off', timeout=240, budget=300, effort='medium')
            studier = make_studier(binary, env)
        connectors = None
        try:
            from connectors import from_environment
            studio = json.loads(Path(args.autopilot).read_text(encoding='utf-8'))
            connectors = from_environment(studio if isinstance(studio, dict) else {})
        except (OSError, ValueError) as error:
            print('Connectors are off for this film:', str(error)[:200], file=sys.stderr)
        extra = {'connectors': connectors} if connectors else {}
        result = asyncio.run(create(args, author=author, review=review, render=render, chooser=chooser,
                                    studier=studier, **extra))
    if result.get('state') == 'ready':
        refresh_usage()
    print(json.dumps(result, ensure_ascii=False))
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a') as stream:
            stream.write('state=' + str(result.get('state')) + '\n')
            stream.write('deliver=' + str(result.get('state') == 'ready').lower() + '\n')
    from notify import notify
    if result.get('claudeIssue') == 'signin':
        notify('signin', engine.name + ' sign-in expired', 'Films use the free backup until you renew. Tap to renew.', '/#account')
    if result.get('state') == 'failed':
        notify('failed', 'A film did not finish', result.get('message', '')[:300], '/#create')
        print('::error::' + result.get('message', 'Film creation failed'))
        sys.exit(1)


if __name__ == '__main__':
    main()
