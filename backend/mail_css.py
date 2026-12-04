"""Finite passive CSS grammar for email presentation, never a stylesheet executor.

No selectors, at-rules, escapes, resource functions, positioning or custom props.
Each admitted declaration is reconstructed from validated tokens.
"""
import re

COLORS = {'transparent', 'currentcolor', 'inherit', 'black', 'white', 'red', 'green', 'blue', 'gray', 'grey', 'silver', 'navy', 'teal', 'maroon', 'purple', 'yellow', 'orange', 'pink', 'brown', 'lime', 'aqua', 'fuchsia', 'olive', 'rebeccapurple'}
ENUMS = {
    'text-align': {'left', 'right', 'center', 'justify', 'start', 'end'},
    'vertical-align': {'top', 'middle', 'bottom', 'baseline', 'text-top', 'text-bottom'},
    'font-style': {'normal', 'italic', 'oblique'},
    'font-weight': {'normal', 'bold', 'bolder', 'lighter', *map(str, range(100, 1000, 100))},
    'text-decoration': {'none', 'underline', 'line-through', 'overline'},
    'text-transform': {'none', 'uppercase', 'lowercase', 'capitalize'},
    'white-space': {'normal', 'nowrap', 'pre', 'pre-wrap', 'pre-line'},
    'word-break': {'normal', 'break-all', 'keep-all', 'break-word'},
    'overflow-wrap': {'normal', 'break-word', 'anywhere'},
    'border-collapse': {'collapse', 'separate'},
    'table-layout': {'auto', 'fixed'},
    'box-sizing': {'border-box', 'content-box'},
    'background-repeat': {'repeat', 'repeat-x', 'repeat-y', 'no-repeat'},
    'object-fit': {'contain', 'cover', 'fill', 'none', 'scale-down'},
    'list-style-type': {'disc', 'circle', 'square', 'decimal', 'none'},
    'display': {'block', 'inline', 'inline-block', 'table', 'table-row', 'table-cell', 'none'},
}


def color(value):
    value = value.lower()
    if value in COLORS or re.fullmatch(r'#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})', value):
        return value
    match = re.fullmatch(r'(rgb|rgba)\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*(0(?:\.\d{1,3})?|1(?:\.0{1,3})?))?\s*\)', value)
    if match and all(int(match[i]) <= 255 for i in (2, 3, 4)) and (match[1] == 'rgba') == bool(match[5]):
        return value
    return None


def length(value, maximum=2048, *, auto=False, percent=True):
    if auto and value == 'auto':
        return value
    if value == '0':
        return value
    match = re.fullmatch(r'(\d{1,4}(?:\.\d{1,2})?|\.\d{1,2})(px|pt|em|rem|%)', value)
    if match:
        number, unit = float(match[1]), match[2]
        if unit == '%':
            return value if percent and number <= 100 else None
        pixels = number * (16 if unit in {'em', 'rem'} else 4 / 3 if unit == 'pt' else 1)
        return value if pixels <= maximum else None
    return None


def style(source):
    result = {}
    for declaration in source[:8192].split(';')[:80]:
        name, sep, value = declaration.partition(':')
        name, value = name.strip().lower(), value.strip()
        important = bool(re.search(r'\s*!important\s*$', value, re.I))
        if important:
            value = re.sub(r'\s*!important\s*$', '', value, flags=re.I)
        if not sep or re.search(r'[\\{}<>@!\x00-\x1f]', value) or '/*' in value or '*/' in value:
            continue
        lower = value.lower()
        safe = None
        if name in ENUMS and lower in ENUMS[name]:
            safe = lower
        elif name in {'color', 'background-color', 'background'}:
            safe = color(lower)  # background shorthand supports colors, never URL resources
        elif name in {'width', 'height', 'min-width', 'min-height', 'max-width', 'max-height'}:
            safe = length(lower, auto=True)
        elif name == 'font-size':
            safe = (lower if re.fullmatch(r'[0-9]{2,3}%', lower) and 50 <= int(lower[:-1]) <= 300 else length(lower, 96, percent=False)) or (lower if lower in {'small', 'medium', 'large', 'x-large'} else None)
        elif name == 'line-height':
            if re.fullmatch(r'[0-3](?:\.\d{1,2})?', lower) and .8 <= float(lower) <= 3:
                safe = lower
            else:
                safe = lower if re.fullmatch(r'[0-9]{2,3}%', lower) and 80 <= int(lower[:-1]) <= 300 else length(lower, 160, percent=False)
        elif name == 'font-family' and re.fullmatch(r'[A-Za-z0-9 ,\-\'\"]{1,160}', value):
            safe = value
        elif name.startswith(('padding', 'margin')) and name in {'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left', 'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left'}:
            tokens = lower.split()
            if 1 <= len(tokens) <= (4 if name in {'padding', 'margin'} else 1) and all(length(t, 256, auto=name.startswith('margin')) for t in tokens):
                safe = ' '.join(tokens)
        elif name in {'border', 'border-top', 'border-right', 'border-bottom', 'border-left'}:
            match = re.fullmatch(r'(\d{1,2}px|0)\s+(solid|dashed|dotted|double|none)\s+(.+)', lower)
            if lower in {'none', '0'}:
                safe = lower
            elif match and length(match[1], 12, percent=False) and color(match[3]):
                safe = lower
        elif name in {'border-radius', 'border-width', 'border-spacing'}:
            tokens = lower.split()
            if 1 <= len(tokens) <= (2 if name == 'border-spacing' else 4) and all(length(t, 64 if name == 'border-radius' else 12, percent=False) for t in tokens):
                safe = ' '.join(tokens)
        elif name in {'letter-spacing', 'word-spacing', 'text-indent'}:
            safe = length(lower, 16 if name == 'letter-spacing' else 64 if name == 'word-spacing' else 256, percent=False)
        elif name in {'background-position', 'background-size'}:
            tokens = lower.split()
            words = {'left','right','top','bottom','center'} if name == 'background-position' else {'auto','cover','contain'}
            if 1 <= len(tokens) <= 2 and all(t in words or length(t) for t in tokens):
                safe = lower
        elif name == 'border-color':
            safe = color(lower)
        elif name == 'border-style' and lower in {'none', 'solid', 'dotted', 'dashed', 'double'}:
            safe = lower
        if safe is not None:
            result[name] = safe + (' !important' if important else '')
    return ';'.join(f'{name}:{value}' for name, value in result.items())
