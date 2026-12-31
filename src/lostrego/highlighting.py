"""Syntax highlighting of the queries.

The words are told apart with the same expression that reads the queries, so
what the colors say is what the program is going to understand.
"""

import re

from PySide6.QtGui import (
    QColor,
    QPalette,
    QSyntaxHighlighter,
    QTextCharFormat,
)

from .expressions import AGGREGATES, FUNCTIONS
from .query import JOIN_WORDS, KEYWORDS, TOKEN_RE

CALLS = {*FUNCTIONS, *AGGREGATES, 'cast', 'now'}
# Words that are only special in some queries, given the first one.
CONTEXTUAL = {'select': JOIN_WORDS, 'update': {'set'},
              'insert': {'into', 'values'}}
ACTIONS = ['', 'other', *CONTEXTUAL]
NULLS_RE = re.compile(r'(nulls)\s+(first|last)\b', re.IGNORECASE)
CALL_RE = re.compile(r'\s*\(')
# With joins, the name of the table goes before.
FIELD_RE = re.compile(r'(?:[^.]+\.)?(?:key|value|size)(?![^.])')
# What can go on in the next line, and how it ends.
OPENINGS = ['', "'", '"', '/*']
KINDS = {"'": 'string', '"': 'field', '/*': 'comment'}
CLOSINGS = {"'": re.compile(r"(?:[^']|'')*'(?!')"),
            '"': re.compile(r'[^"]*"'),
            '/*': re.compile(r'(?s:.*?)\*/')}

# On light and dark backgrounds.
COLORS = {
    'keyword': ('#0b57a4', '#7ab8ff'),
    'function': ('#7b3fa0', '#d3a4f5'),
    'field': ('#00695c', '#6fd3c1'),
    'string': ('#a3330d', '#f2a37e'),
    'number': ('#8a4b00', '#e6c26b'),
    'comment': ('#5f6670', '#9ba4af'),
    'error': ('#b00020', '#ff8a94'),
}


def read_line(line, state=0):
    """Tell apart the words of a line of a query.

    Args:
        line: Text of the line.
        state: What the previous line returned; 0 for the first one.

    Returns:
        A list of ``(start, end, kind)`` and the state for the next line: what
        was left open and the kind of query.
    """
    spans, position = [], 0
    action, opening = divmod(max(state, 0), len(OPENINGS))
    opening = OPENINGS[opening]
    while position < len(line):
        if opening:
            match = CLOSINGS[opening].match(line, position)
            end = match.end() if match else len(line)
            spans.append((position, end, KINDS[opening]))
            position = end
            if match:
                opening = ''
            continue
        match = TOKEN_RE.match(line, position)
        if not match:
            # Either something that ends in another line, if at all, or a
            # character that queries do not have.
            opening = next((text for text in OPENINGS[1:]
                            if line.startswith(text, position)), '')
            end = len(line) if opening else position + 1
            spans.append((position, end, KINDS.get(opening, 'error')))
            position = end
            continue
        kind, text, end = match.lastgroup, match.group(), match.end()
        if kind == 'space':
            if text.strip():
                spans.append((position, end, 'comment'))
            position = end
            continue
        word = text.lower()
        if not action and word == 'explain':
            word = 'select'  # A keyword, before the one of the query.
        elif not action:
            action = ACTIONS.index(word if word in CONTEXTUAL else 'other')
            if word in CONTEXTUAL:
                word = 'select'  # A keyword like any other here.
        nulls = NULLS_RE.match(line, position)
        if kind == 'string':
            spans.append((position, end, 'string'))
        elif kind == 'blob':
            spans.append((position, end,
                          'string' if len(text) % 2 else 'error'))
        elif kind == 'quoted':
            spans.append((position, end, 'field'))
        elif kind == 'number':
            spans.append((position, end, 'number'))
        elif kind == 'name':
            if nulls:
                spans.append((*nulls.span(1), 'keyword'))
                spans.append((*nulls.span(2), 'keyword'))
                end = nulls.end()
            elif word in KEYWORDS or word in CONTEXTUAL.get(
                    ACTIONS[action], ()):
                spans.append((position, end, 'keyword'))
            elif word in CALLS and CALL_RE.match(line, end):
                spans.append((position, end, 'function'))
            elif FIELD_RE.match(text):
                spans.append((position, end, 'field'))
        position = end
    return spans, action * len(OPENINGS) + OPENINGS.index(opening)


class QueryHighlighter(QSyntaxHighlighter):
    """Colors for the query in an editor."""

    def __init__(self, editor):
        super().__init__(editor.document())
        self.dark = None
        self.formats = {}
        self.update_colors(editor.palette())

    def update_colors(self, palette):
        """Choose the colors that can be read on the background."""
        dark = palette.color(QPalette.ColorRole.Base).lightness() < 128
        if dark == self.dark:
            return
        self.dark, self.formats = dark, {}
        for kind, colors in COLORS.items():
            style = self.formats[kind] = QTextCharFormat()
            style.setForeground(QColor(colors[dark]))
            if kind == 'error':
                style.setUnderlineStyle(
                    QTextCharFormat.UnderlineStyle.WaveUnderline)
                style.setUnderlineColor(QColor(colors[dark]))
        self.rehighlight()

    def highlightBlock(self, text):  # noqa: N802
        """Color a line."""
        spans, state = read_line(text, self.previousBlockState())
        # Qt counts UTF-16 units; characters such as emojis take two.
        wide = not text.isascii() and any(char > '\uffff' for char in text)

        def units(position):
            return position + (sum(char > '\uffff' for char
                                   in text[:position]) if wide else 0)

        for start, end, kind in spans:
            self.setFormat(units(start), units(end) - units(start),
                           self.formats[kind])
        self.setCurrentBlockState(state)
