"""How the channel decides what to make next, from its own numbers.

Shorts that stall near 1,000 views fail the first test audience: the idea and the first second are
not strong enough for people to keep watching. Posting time, length and hashtags barely matter.
What matters is one format viewers understand in a second, repeated with a new idea each time.

- normal: the channel's typical film, the median views of its newest grown films. Big channels and
  old films cannot skew it, and young films are not compared on views per day.
- vsNormal: each film's views divided by normal. A HIT is at least 3x normal.
- stage, from the films made in the current format:
    repeat  a hit in the last few films: make the next ones exactly like it, with a new twist
    keep    the format has had a hit: keep making it
    test    the format is new: don't judge it before about 10 films
    switch  20 or more films in this format and no hit: change the idea, not the posting time
"""
import statistics
import time

HIT = 3.0             # a hit is at least this many times the channel's normal
GROWN_DAYS = 3        # most of a Short's first push is over by then
NORMAL_FILMS = 20     # the normal is the median of the newest grown films
REPEAT_FILMS = 5      # after a hit, this many films copy its format
EARLY_FILMS = 10      # a format is not judged before this many films
SWITCH_AFTER = 20     # this many films in a format without a hit: change it

STAGES = ('repeat', 'keep', 'test', 'switch')


def _views(row):
    value = row.get('views')
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def rate(rows):
    """Add vsNormal and hit to each film; return the channel's normal (median views), or None."""
    grown = sorted((r for r in rows if _views(r) is not None and (r.get('ageDays') or 0) >= GROWN_DAYS),
                   key=lambda r: r.get('ageDays') or 0)[:NORMAL_FILMS]
    normal = statistics.median(_views(r) for r in grown) if grown else None
    for row in rows:
        views = _views(row)
        ratio = round(views / normal, 2) if normal and views is not None else None
        row['vsNormal'] = ratio
        row['hit'] = bool(ratio is not None and ratio >= HIT)
    return normal


def in_format(rows, since=None, now=None):
    """The films made since the current format started (all films when no format is set yet)."""
    if not since:
        return list(rows)
    age = max(0.0, ((now or time.time()) - float(since)) / 86400)
    return [r for r in rows if (r.get('ageDays') or 0) <= age + 0.01]


def stage(rows, normal, since=None, now=None):
    """{'stage', 'films', 'grown', 'hits', 'hit', 'sinceHit'} for the current format."""
    films = sorted(in_format(rows, since, now), key=lambda r: r.get('ageDays') or 0)  # newest first
    grown = [r for r in films if (r.get('ageDays') or 0) >= GROWN_DAYS]
    hits = [r for r in films if r.get('hit')]
    out = {'films': len(films), 'grown': len(grown), 'hits': len(hits), 'hit': None, 'sinceHit': None}
    if normal is None:
        out['stage'] = 'test'
        return out
    if hits:
        newest = hits[0]
        after = films.index(newest)
        out.update(hit={'title': newest.get('title', ''), 'url': newest.get('url', ''),
                        'views': _views(newest), 'vsNormal': newest.get('vsNormal')}, sinceHit=after)
        out['stage'] = 'repeat' if after < REPEAT_FILMS else 'keep'
    elif len(grown) >= SWITCH_AFTER:
        out['stage'] = 'switch'
    else:
        out['stage'] = 'test'
    return out


def directive(state, normal):
    """What the stage means for the next film, in words for the writers."""
    if not state or normal is None:
        return ''
    bar = int(round(normal * HIT))
    name = state['stage']
    if name == 'repeat':
        hit = state.get('hit') or {}
        return (f'A HIT: "{hit.get("title", "")}" got {hit.get("views")} views, {hit.get("vsNormal")}x this '
                f'channel\'s normal. Hits come in streaks: make the next {REPEAT_FILMS} films exactly like it '
                '(same format, same kind of idea, same kind of first second) with a new twist each time. '
                'Do not jump to something new.')
    if name == 'keep':
        return ('This format has produced a hit. Keep making it, a new idea every time. After a run of weak '
                'films change the idea, not the posting time or length.')
    if name == 'switch':
        return (f'{state["grown"]} films in this format and none reached {bar} views ({HIT:g}x the normal of '
                f'{int(round(normal))}). Posting more of the same will not break through: CHANGE THE IDEA. '
                'Choose a different format from what gets views on Shorts, and give it a fair test '
                f'of about {EARLY_FILMS} films.')
    return (f'This format has {state["films"]} films so far and no hit yet. Keep it consistent: do not judge '
            f'it before about {EARLY_FILMS} films. A hit is {bar}+ views ({HIT:g}x the normal).')


def summary(rows, since=None, now=None):
    """Rate the films and work out the stage in one go (for lessons.json and the prompts)."""
    normal = rate(rows)
    state = stage(rows, normal, since, now)
    return {'normal': int(round(normal)) if normal is not None else None, 'hitBar': int(round(normal * HIT)) if normal else None,
            **state, 'directive': directive(state, normal)}


FIRST_SECOND = '''THE FIRST SECOND decides whether a Short is shown past its first ~1,000 viewers.
- Sound-off test: someone who sees only the FIRST FRAME, muted, must understand what is happening and
  why it is strange or interesting before a single word is spoken.
- Cold open: put the most surprising moment of the story first (the result, the transformation, the
  thing that should not happen) and explain it afterwards. Never open on a title card, a logo, an
  empty set-up or a question with nothing happening on screen.
- One idea a viewer gets in one second; one clear subject in the middle of the frame.
- Make it as long as the story needs and not one second longer; cut every line that does not move it.'''
