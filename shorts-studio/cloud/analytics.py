"""Learn from the channel's own results, so the next films get more views.

1. collect(): every published film in the library with its numbers. YouTube Analytics (with the
   yt-analytics.readonly permission) adds watch time, how much of each film people watched, how
   many were still watching after the first seconds, shares and subscribers gained. Without that
   permission only views, likes and comments are read.
2. Claude compares the films that did well with the ones that did not and writes lessons: what to
   do more, what to stop, which topics and hooks work, the best length and posting times.
3. The lessons are saved to shorts-studio/autopilot/lessons.json. Every new film, autopilot topic
   choice and idea list reads them (lessons_block()), so the channel keeps learning.

Runs weekly and from the page ("Analyze now"). Numbers are never invented: films without data are
left out, and lessons from fewer than five films are marked as early signs.
"""
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

LESSONS = 'shorts-studio/autopilot/lessons.json'
SETTINGS = 'shorts-studio/autopilot/settings.json'
REPORTS = 'https://youtubeanalytics.googleapis.com/v2/reports'
METRICS = ('views', 'estimatedMinutesWatched', 'averageViewDuration', 'averageViewPercentage', 'likes', 'shares',
           'subscribersGained', 'comments')
MAX_FILMS = 40        # newest published films analyzed
RETENTION_FILMS = 25  # films that also get a watch curve (one request each)
VIDEO_ID = re.compile(r'(?:shorts/|v=|youtu\.be/)([\w-]{11})')


class AnalyticsUnavailable(RuntimeError):
    """Watch-time data cannot be read; views, likes and comments still can."""


def video_id(url):
    match = VIDEO_ID.search(str(url or ''))
    return match.group(1) if match else ''


def report(token, params, opener=urlopen):
    request = Request(REPORTS + '?' + urlencode(params), headers={'Authorization': 'Bearer ' + token})
    try:
        with opener(request, timeout=30) as response:
            data = json.loads(response.read().decode())
    except HTTPError as error:
        body = (error.read() or b'').decode(errors='replace').lower()
        if error.code == 403 and ('accessnotconfigured' in body or 'has not been used' in body or 'disabled' in body):
            raise AnalyticsUnavailable('Turn on the "YouTube Analytics API" in your Google Cloud project, '
                                       'then tap Analyze now again.') from None
        if error.code in (401, 403):
            raise AnalyticsUnavailable('For watch-time data, tap Allow next to your channel in Account → YouTube.') from None
        raise
    names = [c.get('name') for c in data.get('columnHeaders', [])]
    return [dict(zip(names, row)) for row in data.get('rows') or []]


def video_metrics(token, ids, today, opener=urlopen):
    """{video id: totals} for these videos since they were posted."""
    out = {}
    for start in range(0, len(ids), 200):
        rows = report(token, {'ids': 'channel==MINE', 'startDate': '2020-01-01', 'endDate': today,
                              'metrics': ','.join(METRICS), 'dimensions': 'video',
                              'filters': 'video==' + ','.join(ids[start:start + 200]), 'maxResults': 200}, opener)
        for row in rows:
            out[row.get('video')] = {k: row.get(k) for k in METRICS}
    return out


def retention(token, vid, seconds, today, opener=urlopen):
    """How many were still watching after the hook (about 3 s), at the middle and at the end.
    Values are the share of viewers (above 1 when people replay). relative: compared with
    similar videos on YouTube (0.5 = typical, higher is better)."""
    rows = report(token, {'ids': 'channel==MINE', 'startDate': '2020-01-01', 'endDate': today,
                          'metrics': 'audienceWatchRatio,relativeRetentionPerformance',
                          'dimensions': 'elapsedVideoTimeRatio', 'filters': 'video==' + vid}, opener)
    curve = sorted((float(r.get('elapsedVideoTimeRatio') or 0), float(r.get('audienceWatchRatio') or 0),
                    float(r.get('relativeRetentionPerformance') or 0)) for r in rows)
    if not curve:
        return None

    def at(ratio):
        return round(min(curve, key=lambda p: abs(p[0] - ratio))[1], 3)
    hook = min(1.0, 3 / seconds) if seconds else 0.1
    return {'afterHook': at(hook), 'middle': at(0.5), 'end': at(1.0),
            'relative': round(sum(p[2] for p in curve) / len(curve), 3)}


def sign_ins(source):
    """{channel id or '' for the default channel: sign-in}."""
    out = {}
    raw = (source.get('YOUTUBE_OAUTH_JSON') or '').strip()
    if raw:
        try:
            out[''] = json.loads(raw)
        except ValueError:
            pass
    try:
        accounts = json.loads(source.get('YOUTUBE_ACCOUNTS_JSON') or '{}')
    except ValueError:
        accounts = {}
    for channel, value in (accounts.items() if isinstance(accounts, dict) else []):
        if isinstance(value, dict) and value.get('refresh_token'):
            out[channel] = value
    return out


def posted_local(published, zone):
    try:
        from zoneinfo import ZoneInfo
        moment = datetime.fromisoformat(published.replace('Z', '+00:00')).astimezone(ZoneInfo(zone or 'UTC'))
    except (ValueError, TypeError, KeyError, ImportError):
        return '', ''
    return moment.strftime('%A'), moment.strftime('%H:00')


def collect(films, source, zone='UTC', opener=urlopen, now=None):
    """(rows, problem): the newest published films with their numbers, newest first."""
    from trends import NeedsReconnect, access_token, details
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()
    published = [f for f in films if isinstance(f, dict) and video_id(f.get('youtube'))][:MAX_FILMS]
    if not published:
        return [], 'No films have been published to YouTube yet.'
    accounts = sign_ins(source)
    if not accounts:
        return [], 'Connect YouTube on the page to read your films’ numbers.'
    groups = {}
    for film in published:
        channel = film.get('channel') or ''
        groups.setdefault(channel if channel in accounts else '', []).append(film)
    rows, problems, curves = [], [], 0
    for channel, group in groups.items():
        if channel not in accounts:
            problems.append('Some films are on a channel that is no longer connected.')
            continue
        try:
            token = access_token(accounts[channel], opener)
        except NeedsReconnect as error:
            problems.append(str(error))
            continue
        ids = [video_id(f['youtube']) for f in group]
        public = {v['id']: v for v in details(ids, token, opener)}
        try:
            deep = video_metrics(token, ids, today, opener)
        except AnalyticsUnavailable as error:
            deep = None
            problems.append(str(error))
        for film in group:
            vid = video_id(film['youtube'])
            info = public.get(vid)
            if not info:
                continue  # removed or private on YouTube
            seconds = info.get('seconds') or film.get('seconds') or 0
            when = film.get('scheduledFor') or info.get('publishedAt') or info.get('published') or ''
            try:
                moment = datetime.fromisoformat(str(when).replace('Z', '+00:00'))
                moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
                age = max(0.5, (now - moment).total_seconds() / 86400)
            except ValueError:
                age = max(0.5, (now.timestamp() - float(film.get('createdAt') or now.timestamp())) / 86400)
            day, hour = posted_local(str(when), zone)
            profile = film.get('profile') if isinstance(film.get('profile'), dict) else {}
            row = {'title': info['title'] or film.get('title', ''), 'url': 'https://www.youtube.com/shorts/' + vid,
                   'topic': profile.get('topic') or film.get('brief', '')[:160], 'angle': profile.get('angle', ''),
                   'hook': profile.get('hook') or '', 'seconds': seconds, 'language': film.get('language', ''),
                   'writer': film.get('writer', ''), 'voice': profile.get('voice', ''), 'aiMedia': bool(profile.get('aiMedia')),
                   'realPhotos': bool(film.get('sources')), 'hashtags': (film.get('hashtags') or [])[:8],
                   'postedDay': day, 'postedHour': hour, 'ageDays': round(age, 1),
                   'views': info['views'], 'viewsPerDay': round(info['views'] / age, 1),
                   'likes': info['likes'], 'comments': info['comments'], 'channel': channel}
            if deep is not None and vid in deep:
                d = deep[vid]
                row.update(watchedPercent=d.get('averageViewPercentage'), watchedSeconds=d.get('averageViewDuration'),
                           shares=d.get('shares'), subscribersGained=d.get('subscribersGained'))
                if curves < RETENTION_FILMS and age >= 2:
                    try:
                        row['stillWatching'] = retention(token, vid, seconds, today, opener)
                        curves += 1
                    except (AnalyticsUnavailable, HTTPError, ValueError) as error:
                        print('Watch curve unavailable:', str(error)[:120], file=sys.stderr)
            rows.append(row)
    return rows, ' '.join(dict.fromkeys(problems))


FORMAT_NEW = '''"format": a NEW format for the next films: {"name": 2-5 words, "recipe": one or two sentences a
scriptwriter can repeat every time (what is on screen, what the twist is, how it ends), "firstFrame": what
the viewer sees in the very first frame, muted, "why": the numbers behind the choice}. A format is a recipe
viewers get in one second (e.g. "a town with one strange rule", "two identical objects, one does
something impossible", "the hidden reason behind something you use every day"), repeated with a new idea
every time. Base it on what gets views: this channel's films with the highest vsNormal, and the
most-viewed Shorts on the subject (if listed). Pick one format, not a mix, and make it the channel's own
(own visuals, voice and ideas), never a copy of another channel's videos.'''
FORMAT_KEEP = '''"format": the current format, kept under the same name, with "recipe" and "firstFrame" sharpened by
what its best films share: {"name", "recipe", "firstFrame", "why"}.'''


def lessons_prompt(rows, settings, plan=None, views=None, current=None):
    """plan: strategy.summary() of these rows; views: the most-viewed Shorts on the subject (trends);
    current: the channel's format so far ({name, recipe, firstFrame}) or None."""
    from strategy import FIRST_SECOND, HIT
    deep = any('watchedPercent' in r for r in rows)
    plan = plan or {}
    switch = plan.get('stage') == 'switch' or not current
    if current:
        fmt = (f'CURRENT FORMAT: {json.dumps(current, ensure_ascii=False)}. Stage: {plan.get("stage")}. '
               + plan.get('directive', ''))
    else:
        fmt = 'The channel has no fixed format yet. ' + plan.get('directive', '')
    data = ''
    if views:
        from trends import prompt_block
        data = prompt_block(views)
    return f'''You are the analyst for a YouTube Shorts channel that makes short animated explainers.
Subject: {settings.get('domain') or 'Science and general knowledge'}. Audience: {settings.get('audience', 'General')}.
Below are the channel's own films with their real numbers (newest first). vsNormal is the fairest way to
compare films: views divided by this channel's normal ({plan.get('normal')} views, the median of its newest
grown films). A HIT is {HIT:g}x normal or more ({plan.get('hitBar')}+ views). Do not rank films by
viewsPerDay: Shorts get most of their views in the first days, so it only rewards young films. Films
under 3 days old are still growing.
{'watchedPercent is the average share of the film watched; stillWatching.afterHook is the share of viewers still watching after the first ~3 seconds (the hook), middle and end are later points, and above 1 means people replayed; relative compares the curve with similar Shorts on YouTube (0.5 is typical).' if deep else 'Only views, likes and comments are available (no watch-time data).'}

How Shorts grow: a new Short is shown to a small group first; if they swipe away, it stops near 1,000
views. Most of the difference comes from the idea (the format) and the first second, not posting time,
day, length or hashtags. Hits come in streaks, so after a hit the next films should copy its format.
{fmt}

Find out why some films get more views than others. Compare the films with the highest vsNormal with
the lowest: topics, formats, angles, hooks (the first sentence and what is on screen first), length,
real photos vs animation, AI media and (when available) how many people stay past the hook and to the
end. Only state what the numbers support; with fewer than 5 films, call the lessons early signs. Never
invent numbers. Write rules a scriptwriter can follow in the next film.
{FIRST_SECOND}

FILMS:
{json.dumps(rows, ensure_ascii=False)}
{data}
Return ONLY JSON: {{"summary": 2-3 plain sentences on what drives views on this channel,
"working": [{{"lesson": string, "evidence": the numbers behind it}}] (up to 6),
"notWorking": [{{"lesson": string, "evidence": string}}] (up to 6),
"rules": [up to 8 short, concrete instructions for the next films, e.g. "Show the result in the first frame, explain it after"],
{FORMAT_NEW if switch else FORMAT_KEEP},
"moreTopics": [up to 6 kinds of topics to make more of], "lessTopics": [up to 6 kinds to make less of],
"hooks": [up to 4 opening lines from the best films that worked, quoted exactly],
"bestSeconds": the film length in seconds that works best, or null,
"bestTimes": [up to 3 posting times like "Friday 18:00", only if the data shows a clear difference],
"experiments": [up to 3 things to try next to learn more]}}'''


def clean_lessons(raw, rows, problem='', plan=None, previous=None):
    from backup import text

    def items(key, limit, size=240):
        value = raw.get(key) if isinstance(raw, dict) else None
        return [text(x, size) for x in (value if isinstance(value, list) else []) if isinstance(x, str) and x.strip()][:limit]

    def findings(key):
        value = raw.get(key) if isinstance(raw, dict) else None
        out = []
        for x in (value if isinstance(value, list) else [])[:6]:
            if isinstance(x, dict) and text(x.get('lesson'), 240):
                out.append({'lesson': text(x['lesson'], 240), 'evidence': text(x.get('evidence'), 240)})
        return out
    if not isinstance(raw, dict) or not text(raw.get('summary'), 600):
        raise ValueError('No summary')
    rules = items('rules', 8)
    if not rules:
        raise ValueError('No rules')
    try:
        best = int(raw.get('bestSeconds')) if raw.get('bestSeconds') is not None else None
        best = best if best and 15 <= best <= 60 else None
    except (TypeError, ValueError):
        best = None
    now = int(time.time())
    plan = plan or {}
    top = sorted(rows, key=lambda r: (-(r['vsNormal'] if r.get('vsNormal') is not None else -1), -r['viewsPerDay']))
    out = {'updatedAt': now, 'films': len(rows), 'early': len(rows) < 5, 'problem': problem,
           'summary': text(raw['summary'], 600), 'working': findings('working'), 'notWorking': findings('notWorking'),
           'rules': rules, 'moreTopics': items('moreTopics', 6, 120), 'lessTopics': items('lessTopics', 6, 120),
           'hooks': items('hooks', 4, 200), 'bestSeconds': best, 'bestTimes': items('bestTimes', 3, 40),
           'experiments': items('experiments', 3),
           'table': [{k: r.get(k) for k in ('title', 'url', 'views', 'vsNormal', 'hit', 'viewsPerDay', 'likes',
                                            'watchedPercent', 'subscribersGained', 'ageDays', 'seconds')}
                     | {'afterHook': (r.get('stillWatching') or {}).get('afterHook')} for r in top[:30]]}
    if plan:
        out['plan'] = {k: plan.get(k) for k in ('normal', 'hitBar', 'stage', 'films', 'grown', 'hits', 'hit',
                                                'sinceHit', 'directive')}
    fmt = clean_format(raw.get('format'), (previous or {}).get('format'), plan.get('stage'), now)
    if fmt:
        out['format'] = fmt
    return out


def clean_format(new, old, stage, now):
    """The channel's format. It stays the same (and keeps its start date) until the stage is 'switch':
    a format is only judged after enough films, so the analyst may sharpen its wording, not replace it."""
    from backup import text
    old = old if isinstance(old, dict) and text(old.get('name'), 80) else None
    new = new if isinstance(new, dict) and text(new.get('name'), 80) else None

    def fields(x):
        return {'name': text(x.get('name'), 80), 'recipe': text(x.get('recipe'), 400),
                'firstFrame': text(x.get('firstFrame'), 300), 'why': text(x.get('why'), 300)}
    if old and stage != 'switch':
        kept = {**old}
        if new:  # sharpened wording, same format
            kept.update({k: v for k, v in fields(new).items() if v and k != 'name'})
        return kept
    if new:
        return {**fields(new), 'since': now, 'previous': old.get('name') if old else ''}
    return old


def lessons_block(path=LESSONS):
    """What the channel's own numbers taught, written for the film, topic and idea prompts."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    if not isinstance(data, dict) or not data.get('rules'):
        return ''
    lines = [f'\nLESSONS FROM THIS CHANNEL\'S OWN ANALYTICS ({data.get("films", 0)} films'
             + (', early signs' if data.get('early') else '') + '). Follow them unless the brief says otherwise:']
    lines += ['- ' + r for r in data['rules'][:8]]
    if data.get('moreTopics'):
        lines.append('Topics that get views here: ' + '; '.join(data['moreTopics'][:6]))
    if data.get('lessTopics'):
        lines.append('Topics that get few views here: ' + '; '.join(data['lessTopics'][:6]))
    if data.get('hooks'):
        lines.append('Openings that worked: ' + ' | '.join(f'"{h}"' for h in data['hooks'][:4]))
    if data.get('bestSeconds'):
        lines.append(f'Best length so far: about {data["bestSeconds"]} seconds.')
    return '\n'.join(lines) + '\n' + format_block(data)


def format_block(data):
    """The channel's format and what its numbers say to do next ('' before the first analysis with it)."""
    fmt = data.get('format') if isinstance(data.get('format'), dict) else None
    plan = data.get('plan') if isinstance(data.get('plan'), dict) else {}
    lines = []
    if fmt and fmt.get('name'):
        lines.append(f'\nTHE CHANNEL\'S FORMAT: "{fmt["name"]}". ' + (fmt.get('recipe') or '')
                     + (f' First frame: {fmt["firstFrame"]}' if fmt.get('firstFrame') else ''))
        lines.append('Every film and idea uses this format, with a new idea each time, unless the owner\'s brief '
                     'asks for something else. Viewers should recognise the format in one second.')
    if plan.get('normal'):
        lines.append(f'The channel\'s normal is {plan["normal"]} views; a hit is {plan.get("hitBar")}+ views.')
    if plan.get('directive') and plan.get('stage') != 'switch':
        lines.append(plan['directive'])
    return '\n'.join(lines) + '\n' if lines else ''


def saved_views(lane, path=None):
    """The most-viewed Shorts on a topic's subject, as the ideas step last saved them (or None)."""
    from trends import TRENDS
    try:
        saved = json.loads(Path(path or TRENDS).read_text(encoding='utf-8')).get('lanes', {}).get(lane or 'default')
    except (OSError, ValueError, AttributeError):
        return None
    return saved if isinstance(saved, dict) and saved.get('top') else None


async def claude_lessons(prompt):
    """Lessons from the AI chosen in Settings (Claude or ChatGPT); text only, no web."""
    import ai
    from actions_film import make_author
    from agent import json_result
    engine = ai.engine()
    binary = shutil.which(engine.binary)
    if not binary or not engine.signed_in(os.environ):
        raise RuntimeError(engine.name + ' is not connected')
    with tempfile.TemporaryDirectory(prefix=engine.key + '-home-') as home:
        author = make_author(binary, engine.env(home), 'off', effort='medium')
        return json_result(await author(prompt))


def main():
    from actions_deliver import Library, RepositoryFile, summary
    settings = {}
    try:
        settings = json.loads(Path(SETTINGS).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    from slots import topics_of
    from strategy import summary as strategy_summary
    lane, first = topics_of(settings)[0]
    films = Library(os.environ['GITHUB_REPOSITORY']).index()
    rows, problem = collect(films, os.environ, settings.get('timezone') or 'UTC')
    target = RepositoryFile(LESSONS)
    old = target.read({}) or {}
    if not rows:
        target.write({**old, 'problem': problem or 'No numbers yet.', 'checkedAt': int(time.time())},
                     'Shorts Studio analytics: nothing to learn yet')
        summary('Nothing to learn yet. ' + problem)
        return
    print(f'Read the numbers of {len(rows)} films.', file=sys.stderr)
    current = old.get('format') if isinstance(old.get('format'), dict) and old['format'].get('name') else None
    plan = strategy_summary(rows, (current or {}).get('since'))
    print(f'Normal {plan["normal"]} views, {plan["hits"]} hits, stage {plan["stage"]}.', file=sys.stderr)
    prompt = lessons_prompt(rows, first, plan, saved_views(lane), current)
    import ai
    who = ai.name()

    def clean(raw):
        return clean_lessons(raw, rows, problem, plan, old)
    try:
        raw = asyncio.run(claude_lessons(prompt))
        lessons = clean(raw)
    except Exception as error:
        print(who + ' could not analyze the films:', str(error)[:300], file=sys.stderr)
        from backup import ask, writers_from_env
        lessons, _ = ask(writers_from_env(), prompt, clean)
        who = 'the free backup writer'
    lessons['by'] = who
    lessons['checkedAt'] = lessons['updatedAt']
    target.write(lessons, 'Shorts Studio analytics: new lessons')
    summary(f'{who} studied {len(rows)} films. {lessons["summary"]}' + (' ' + problem if problem else ''))
    from notify import notify
    notify('ideas', 'New lessons from your analytics', lessons['summary'][:180], '/#insights')


# ---- Before each film: which Up next idea is most likely to get views ----

def snapshot(out, source=None, settings_path=SETTINGS):
    """Film job step: read every published film's numbers right now (no AI) and save them for the
    review before the film. Uses the owner's GitHub token only to read the private film library.
    Never fails the film."""
    from actions_deliver import Library
    source = os.environ if source is None else source
    try:
        settings = json.loads(Path(settings_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = {}
    try:
        library = Library(source['GITHUB_REPOSITORY'])
        releases = library.json('GET', '/releases?per_page=100') or []
        found = [r for r in releases if r.get('draft') and r.get('name') == Library.NAME]
        films = []
        if found:
            library.release = found[0]
            films = library.index()
        rows, problem = collect(films, source, (settings or {}).get('timezone') or 'UTC')
    except Exception as error:
        print('The latest numbers could not be read; the weekly lessons are used:', str(error)[:200], file=sys.stderr)
        return None
    if not rows:
        print('No numbers to read yet.', problem, file=sys.stderr)
        return None
    data = {'at': int(time.time()), 'problem': problem, 'rows': rows[:25]}
    Path(out).write_text(json.dumps(data, ensure_ascii=False))
    print(f'Read the latest numbers of {len(rows)} films.' + (' ' + problem if problem else ''), file=sys.stderr)
    return data


def numbers_table(rows, since=None):
    """The fresh numbers, newest first, each against the channel's normal, and what they say to do next."""
    from strategy import summary as strategy_summary
    rows = [dict(r) for r in rows]
    plan = strategy_summary(rows, since)
    if plan['normal']:
        head = (f"THIS CHANNEL'S FILMS, READ JUST NOW (newest first). Normal: {plan['normal']} views "
                f"(median of the newest grown films); a hit is {plan['hitBar']}+ views. Compare films by "
                "x normal, not views per day.")
    else:
        head = "THIS CHANNEL'S FILMS, READ JUST NOW (newest first):"
    lines = [head]
    for r in rows[:20]:
        extra = [f'{r.get("likes", 0)} likes', f'{r.get("comments", 0)} comments']
        if r.get('watchedPercent') is not None:
            extra.append(f'watched {round(r["watchedPercent"])}%')
        kept = (r.get('stillWatching') or {}).get('afterHook')
        if kept is not None:
            extra.append(f'{round(kept * 100)}% stayed past the start')
        if r.get('subscribersGained'):
            extra.append(f'+{r["subscribersGained"]} subscribers')
        lines.append(f'- "{r.get("title", "")}" ({r.get("ageDays")} days old, {r.get("seconds")} s, posted '
                     f'{r.get("postedDay", "")} {r.get("postedHour", "")}): {r.get("views")} views'
                     + (f' ({r["vsNormal"]}x normal{", A HIT" if r.get("hit") else ""})' if r.get('vsNormal') is not None else '')
                     + ', ' + ', '.join(extra) + (f'. Opening line: "{r["hook"]}"' if r.get('hook') else ''))
    if plan.get('directive'):
        lines.append('WHAT THE NUMBERS SAY: ' + plan['directive'])
    return '\n'.join(lines) + '\n'


def evidence_text(path=LESSONS, views=None, numbers=None):
    """The channel's lessons and film numbers plus the most-viewed Shorts, for the review before a
    film ('' if there is nothing to go on). Fresh numbers, when read, replace the weekly table."""
    from trends import prompt_block
    parts = [lessons_block(path)]
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    table = data.get('table') if isinstance(data, dict) else None
    rows = numbers.get('rows') if isinstance(numbers, dict) else None
    fmt = data.get('format') if isinstance(data, dict) and isinstance(data.get('format'), dict) else {}
    if isinstance(rows, list) and rows:
        parts.append(numbers_table(rows, fmt.get('since')))
    elif isinstance(table, list) and table:
        parts.append("This channel's films, best first:\n" + '\n'.join(
            f'- "{r.get("title", "")}": {r.get("views")} views'
            + (f' ({r["vsNormal"]}x normal)' if r.get('vsNormal') is not None else f', {r.get("viewsPerDay")}/day')
            + (f', watched {r["watchedPercent"]}%' if r.get('watchedPercent') is not None else '')
            + (f', {round(r["afterHook"] * 100)}% stayed past the start' if r.get('afterHook') is not None else '')
            for r in table[:20] if isinstance(r, dict)) + '\n')
    if views:
        parts.append(prompt_block(views))
    return ''.join(p for p in parts if p)


def idea_review_prompt(pool, evidence, settings, brief=''):
    ideas = [{'id': x['id'], 'topic': x.get('topic', ''), 'angle': x.get('angle', ''), 'why': x.get('reason', ''),
              'signal': x.get('signal', ''), 'addedBy': 'owner' if x.get('source') == 'you' else {'chatgpt': 'ChatGPT', 'backup': 'the free backup'}.get(x.get('source'), 'Claude')} for x in pool]
    if brief:
        choice = (f'The owner chose this film\'s topic: "{brief[:600]}". Do not change the topic: your fixes are '
                  'about how to make it (hook, title, length, pacing, examples). Leave pick null and remove empty.')
    elif ideas:
        choice = f'''Then judge each idea in the Up next list against the evidence. Pick the ONE idea most likely
to make viewers stop scrolling, watch to the end and subscribe. If THE CHANNEL'S FORMAT is given,
pick an idea in that format, and after a hit one most like the hit. Mark an idea for removal when it does
not fit the channel's format, or when the evidence shows people are not interested in it (it is the kind of topic that got few views here, or
nothing like it gets views on Shorts), and say why with the number behind it. Keep ideas you are unsure
about. If no idea is worth making, set pick to null and describe in "direction" the kind of topic to
research instead, based on what got views.
UP NEXT IDEAS:
{json.dumps(ideas, ensure_ascii=False)}'''
    else:
        choice = ('There is no Up next list: leave pick null and describe in "direction" the kind of topic to '
                  'research for this film, based on what got views.')
    return f'''You are the producer of a YouTube Shorts channel. Before the next film is made, study the real
numbers below and decide how this film gets more views, likes and subscribers than the last ones.
Subject: {settings.get('domain') or 'General knowledge'}. Audience: {settings.get('audience', 'General')}.
1. Mistakes: compare the recent films with the channel's best (views against the channel's normal,
likes, comments and, when shown, how many stayed past the start and how much was watched; not views per
day, which only rewards young films). Name what the weaker films did wrong: format, topic, what the
first frame showed, opening line, title, length. Shorts that stop near 1,000 views lost the first test
audience in the first second, so look there first. Only what the numbers support, with the numbers.
2. Fixes: up to 5 short, concrete instructions the writer must follow in THIS film to avoid those
mistakes and repeat what worked. One of them says exactly what the first frame shows.
3. {choice}
Do not search the web; use only this evidence. Never invent numbers.
{evidence}
Return ONLY JSON: {{"mistakes": [up to 4 short findings with the numbers], "fixes": [up to 5 instructions],
"pick": the chosen id or null, "why": one short sentence, "remove": [{{"id": string, "why": short reason
with the evidence}}], "direction": "" or the kind of topic to research instead}}'''


def clean_review(raw, pool):
    """{idea, removed, why, mistakes, fixes, direction}. Ideas the owner added are never removed."""
    from backup import text
    if not isinstance(raw, dict):
        raise ValueError('No review')
    by_id = {x['id']: x for x in pool}
    pick = raw.get('pick')
    if pick is not None and pick not in by_id:
        raise ValueError('The chosen idea is not in the list')
    removed = []
    for item in raw.get('remove') if isinstance(raw.get('remove'), list) else []:
        idea = by_id.get(item.get('id')) if isinstance(item, dict) else None
        if idea and idea['id'] != pick and idea.get('source') != 'you' and idea['id'] not in {r['id'] for r in removed}:
            removed.append({'id': idea['id'], 'topic': idea.get('topic', ''), 'why': text(item.get('why'), 200)})
    direction = text(raw.get('direction'), 400)
    if pick is None and not removed and not direction and pool:
        pick = pool[0]['id']  # "none" without saying why: keep the list's order

    def notes(key, limit):
        value = raw.get(key)
        return [text(x, 300) for x in (value if isinstance(value, list) else []) if isinstance(x, str) and x.strip()][:limit]
    return {'idea': by_id[pick] if pick else None, 'removed': removed, 'why': text(raw.get('why'), 300),
            'mistakes': notes('mistakes', 4), 'fixes': notes('fixes', 5), 'direction': direction}


def review_block(review, by='The AI'):
    """What the review before this film found, for the topic and film prompts ('' when nothing)."""
    if not review or not (review.get('fixes') or review.get('mistakes') or review.get('direction')):
        return ''
    lines = [f"\nBEFORE THIS FILM, {by.upper()} STUDIED THE CHANNEL'S LATEST NUMBERS."]
    if review.get('mistakes'):
        lines.append('Mistakes in recent films: ' + ' | '.join(review['mistakes']))
    if review.get('fixes'):
        lines.append('Do this in this film (these come first, before the general lessons):')
        lines += ['- ' + x for x in review['fixes']]
    if review.get('direction') and not review.get('idea'):
        lines.append('If you choose the topic: ' + review['direction'])
    return '\n'.join(lines) + '\n'


def cli(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == '--snapshot':
        snapshot(argv[1])
        return 0
    main()
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
