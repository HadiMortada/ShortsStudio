"""Study how the most-viewed Shorts on a subject are made, before making our own.

The film job already knows the most-viewed recent Shorts on the film's subject (trends.py). Here the
AI chosen in Settings (Claude or ChatGPT) looks at their preview pictures and numbers (title,
length, views per day, likes) and writes a short format blueprint: how the winners open, how long
they are, real footage or animation, how the titles read. The writer then makes our film the same
way, with its own script and visuals. Only the format is copied, never anyone's content.

The AI cannot watch the videos or read their scripts (YouTube gives captions only to the owner), so
the study works from what is public: numbers, titles and the preview picture YouTube shows.
"""
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

VIDEO_ID = re.compile(r'(?:shorts/|v=|youtu\.be/)([\w-]{11})')
MAX_WINNERS = 8
CAPTION_ADVICE = re.compile(r'caption|subtitle|on-screen text|text on screen|burned.in text|text box', re.I)
TILE = (270, 480)  # each preview in the contact sheet (portrait, like a Short)


def winners(views, limit=MAX_WINNERS, now=None):
    """The most-viewed Shorts from the view data, best first, with views per day and likes per 1,000."""
    now = now or datetime.now(timezone.utc)
    out = []
    for item in (views or {}).get('top') or []:
        if not isinstance(item, dict):
            continue
        match = VIDEO_ID.search(str(item.get('url', '')))
        if not match:
            continue
        try:
            published = datetime.fromisoformat(str(item.get('published'))[:10]).replace(tzinfo=timezone.utc)
            days = max(1.0, (now - published).total_seconds() / 86400)
        except ValueError:
            days = None
        views_n = int(item.get('views') or 0)
        out.append({'id': match.group(1), 'title': str(item.get('title', ''))[:150], 'views': views_n,
                    'viewsPerDay': round(views_n / days) if days else None,
                    'likesPer1000': round(1000 * int(item.get('likes') or 0) / views_n, 1) if views_n else None,
                    'seconds': int(item.get('seconds') or 0) or None, 'channel': str(item.get('channel', ''))[:80]})
    out.sort(key=lambda v: -v['views'])
    return out[:limit]


def fetch_preview(video_id, opener=urlopen):
    """The public preview picture YouTube shows for a video (only from i.ytimg.com)."""
    for name in ('oardefault.jpg', 'hq2.jpg', 'hqdefault.jpg'):
        url = f'https://i.ytimg.com/vi/{video_id}/{name}'
        try:
            with opener(Request(url, headers={'User-Agent': 'ShortsStudio'}), timeout=15) as response:
                data = response.read(3_000_000)
            if len(data) > 2000:
                return data
        except Exception:
            continue
    return None


def contact_sheet(pictures, out, run=subprocess.run):
    """One PNG with the previews side by side in reading order (left to right, top to bottom)."""
    width, height = TILE
    with tempfile.TemporaryDirectory(prefix='study-') as folder:
        inputs, chains = [], []
        for n, data in enumerate(pictures):
            path = Path(folder) / f'{n}.jpg'
            path.write_bytes(data)
            inputs += ['-i', str(path)]
            # Shorts previews may be landscape with the vertical frame in the middle: fill a portrait tile.
            chains.append(f'[{n}:v]scale={width}:{height}:force_original_aspect_ratio=increase,'
                          f'crop={width}:{height},setsar=1[t{n}]')
        columns = min(4, len(pictures))
        rows = -(-len(pictures) // columns)
        graph = ';'.join(chains) + ';' + ''.join(f'[t{n}]' for n in range(len(pictures))) + \
            f'concat=n={len(pictures)}:v=1:a=0,tile={columns}x{rows}:padding=6:color=white[out]'
        run(['ffmpeg', '-y', '-v', 'error', *inputs, '-filter_complex', graph, '-map', '[out]', '-frames:v', '1', str(out)],
            check=True, timeout=60)
    return out


def study_prompt(found, subject):
    lines = []
    for n, v in enumerate(found, 1):
        facts = [f'{v["views"]:,} views']
        if v['viewsPerDay']:
            facts.append(f'{v["viewsPerDay"]:,}/day')
        if v['likesPer1000'] is not None:
            facts.append(f'{v["likesPer1000"]} likes per 1,000 views')
        if v['seconds']:
            facts.append(f'{v["seconds"]} s long')
        lines.append(f'{n}. "{v["title"]}" ({v["channel"]}): ' + ', '.join(facts))
    return f'''You study YouTube Shorts for a channel about: {subject}.
The picture shows the preview of the {len(found)} most-viewed recent Shorts on this subject, numbered in
reading order (left to right, top to bottom), and here are their numbers:
{chr(10).join(lines)}

Work out HOW these winners are made, not what they say: what the viewer sees in the first second
(a real object or person, footage or animation, bright or dark, how big any text is), how long they
are, how the titles are written (a statement, a question, a number, a challenge), the pace and the
style. Count how many of them share each pattern (e.g. "6 of 8 open on real footage of the object").
Then write the blueprint our next film should follow to be made the same way.
Rules: copy only the format. Never copy anyone's script, characters, footage, music, logo or title.
If the pictures are too small to judge something, say so instead of guessing.
What OUR films are, so the blueprint fits them: animated motion graphics (with real archive photos when
useful), not camera footage, so turn what you see into what animation can do (e.g. a large realistic
drawing of the object already moving). Our films already get automatic word-by-word captions of the
narration, so never ask for subtitles, caption boxes or text that repeats the narration. The length is
decided by our channel's own numbers, so do not give one.
If most of these Shorts are not about this subject, set "relevant" to false and keep the blueprint to
general format patterns (the first second and the pace).
Return ONLY JSON: {{"relevant": true or false, "findings": [up to 6 short patterns with counts],
"blueprint": [up to 5 concrete instructions for our film: the first second, title, visual style, pace],
"titleExample": one example title for our own film in that style}}'''


def clean_study(raw, found):
    from backup import text
    if not isinstance(raw, dict):
        raise ValueError('No study')

    def items(key, limit):
        value = raw.get(key)
        return [text(x, 240) for x in (value if isinstance(value, list) else []) if isinstance(x, str) and x.strip()][:limit]
    # Our films already carry the captions: advice to add subtitles would put them on screen twice.
    blueprint = [x for x in items('blueprint', 6) if not CAPTION_ADVICE.search(x)][:5]
    if not blueprint:
        raise ValueError('The study has no blueprint')
    return {'relevant': raw.get('relevant') is not False, 'findings': items('findings', 6), 'blueprint': blueprint,
            'titleExample': text(raw.get('titleExample'), 100),
            'studied': [f'https://www.youtube.com/shorts/{v["id"]}' for v in found]}


def study_block(study, by='The AI'):
    """The blueprint, written for the film writer ('' when there is none)."""
    if not study or not study.get('blueprint'):
        return ''
    lines = [f"\nHOW THE MOST-VIEWED SHORTS ON THIS SUBJECT ARE MADE ({by} studied {len(study.get('studied', []))} of them just now)."]
    if study.get('relevant') is False:
        lines.append('They are not about this subject, so only their general format applies.')
    if study.get('findings'):
        lines.append('What they share: ' + ' | '.join(study['findings']))
    lines.append('Make this film the same way, with your own script and visuals (never copy their content). '
                 "Where this conflicts with the channel's own lessons or the rules above, those win:")
    lines += ['- ' + x for x in study['blueprint']]
    if study.get('titleExample'):
        lines.append(f'A title in that style: "{study["titleExample"]}"')
    return '\n'.join(lines) + '\n'


async def study_winners(ask, views, subject, workdir, fetch=None, sheet=None):
    """Look at the winners and return the study, or None when there is nothing to study or it fails.
    ask(prompt, images) -> the AI's answer text."""
    from agent import json_result
    fetch, sheet = fetch or fetch_preview, sheet or contact_sheet
    found = winners(views)
    if len(found) < 3:
        return None
    pictures, kept = [], []
    for v in found:
        data = fetch(v['id'])
        if data:
            pictures.append(data)
            kept.append(v)
    if len(kept) < 3:
        print('Could not load enough preview pictures to study the winners.', file=sys.stderr, flush=True)
        return None
    try:
        picture = sheet(pictures, Path(workdir) / 'winners.png')
        answer = await ask(study_prompt(kept, subject), [Path(picture).read_bytes()])
        return clean_study(json_result(answer), kept)
    except Exception as error:
        print('The winners could not be studied:', str(error)[:200], file=sys.stderr, flush=True)
        return None
