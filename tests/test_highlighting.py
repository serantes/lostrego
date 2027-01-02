"""Colors of the queries."""

import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import lostrego
from lostrego import query
from lostrego.editor import QueryText
from lostrego.highlighting import CALLS, COLORS, read_line

MANUAL = (Path(lostrego.__file__).parent / 'docs' / 'manual.md').read_text(
    encoding='utf-8')
EXAMPLES = re.findall(r'```sql\n(.*?)```', MANUAL, re.DOTALL) + [
    "SELECT 'a\n''b' FROM t -- it's\nWHERE key = X'00' /* 'x\n\"y */ OR 1=1",
    "SELECT 'a''\nb', 1 FROM t",
    'SELECT key AS "a\nb", "value.c d" FROM "from" WHERE value.from = -1.5e3',
    "SELECT ''''  , '' FROM t WHERE key LIKE '--' AND size > 3 /**/",
    "UPDATE t SET value = 'x' WHERE value.set = 1",
]


def read(text):
    """Kinds of the characters of a text, line by line."""
    kinds, state = [], 0
    for line in text.split('\n'):
        spans, state = read_line(line, state)
        found = [None] * len(line)
        last = 0
        for start, end, kind in spans:
            assert last <= start < end <= len(line)
            found[start:end] = [kind] * (end - start)
            last = end
        kinds += [*found, 'break']
    return kinds[:-1], state


def words(text):
    """Colored words of a line."""
    return [(text[start:end], kind) for start, end, kind
            in read_line(text)[0]]


@pytest.mark.parametrize('text', EXAMPLES)
def test_same_as_the_parser(text):
    """Reading by lines gives what the parser reads as a whole."""
    query.parse(text)
    kinds, state = read(text)
    assert state % 4 == 0 and 'error' not in kinds
    expected = {'keyword': 'keyword', 'string': 'string', 'number': 'number',
                'quoted': 'field'}
    covered = set()
    for token in query.tokenize(text):
        places = [index for index in range(
            token.position, token.position + len(token.text))
            if text[index] != '\n']
        covered.update(places)
        found = {kinds[index] for index in places}
        if token.kind in expected:
            assert found == {expected[token.kind]}, token
        elif token.kind == 'name' and token.value.lower() in CALLS:
            assert found <= {'function', None}
    for index, kind in enumerate(kinds):  # The rest are comments and spaces.
        if index not in covered and text[index] not in ' \n;':
            assert kind == 'comment'


def test_words_that_depend_on_the_query():
    """Some words are only special in their place."""
    assert words('update t set value.set = 1') == [
        ('update', 'keyword'), ('set', 'keyword'), ('value.set', 'field'),
        ('1', 'number')]
    assert words('INSERT INTO t (key) VALUES (NOW())') == [
        ('INSERT', 'keyword'), ('INTO', 'keyword'), ('key', 'field'),
        ('VALUES', 'keyword'), ('NOW', 'function')]
    assert words('SELECT count, values, set, update, keys') == [
        ('SELECT', 'keyword')]
    assert words('ORDER BY size NULLS last') == [
        ('ORDER', 'keyword'), ('BY', 'keyword'), ('size', 'field'),
        ('NULLS', 'keyword'), ('last', 'keyword')]
    _, state = read_line('-- comment')
    _, state = read_line('UPDATE t', state)
    assert read_line('SET', state)[0] == [(0, 3, 'keyword')]


@pytest.mark.parametrize('text, closing, kind', [
    ("'open", "'", 'string'), ('"open', '"', 'field'),
    ('/* open', '*/', 'comment')])
def test_unclosed(text, closing, kind):
    """What is not closed goes on until it is."""
    kinds, state = read(f'SELECT {text}\nmore\n')
    assert set(kinds[7:]) == {kind, 'break'} and state % 4
    for other in ("'", '"', '*/'):
        spans, after = read_line(f'x {other} FROM', state)
        assert (after % 4 == 0) == (other == closing)
        assert spans[-1][2] == ('keyword' if other == closing else kind)


def test_errors():
    """Characters out of place are marked."""
    assert words('? key ñ #') == [('?', 'error'), ('key', 'field'),
                                  ('#', 'error')]
    assert words("X'0'") == [("X'0'", 'error')]
    assert words('') == []


def luminance(color):
    """Relative luminance, as defined for the accessibility of the web."""
    parts = [part / 12.92 if part <= 0.04045
             else ((part + 0.055) / 1.055) ** 2.4
             for part in (color.redF(), color.greenF(), color.blueF())]
    return sum(part * weight for part, weight
               in zip(parts, (0.2126, 0.7152, 0.0722)))


def test_editor_colors():
    """The colors follow the theme, can be read and are only colors."""
    app = QApplication.instance() or QApplication([])
    text = "SELECT '😀' , key\nFROM t"
    editor = QueryText(text)

    def colors(line):
        block = editor.document().findBlockByNumber(line)
        return [(item.start, item.length, item.format.foreground().color())
                for item in block.layout().formats()]

    for dark, base in enumerate(('#ffffff', '#1d2023')):
        palette = QPalette(editor.palette())
        palette.setColor(QPalette.ColorRole.Base, QColor(base))
        editor.setPalette(palette)
        app.processEvents()
        expected = {kind: QColor(pair[dark]) for kind, pair in COLORS.items()}
        # The emoji takes two units.
        assert colors(0) == [(0, 6, expected['keyword']),
                             (7, 4, expected['string']),
                             (14, 3, expected['field'])]
        assert colors(1) == [(0, 4, expected['keyword'])]
        for color in expected.values():
            light, low = sorted((luminance(color), luminance(QColor(base))),
                                reverse=True)
            assert (light + 0.05) / (low + 0.05) >= 4.5, color.name()
    assert editor.toPlainText() == text
    assert not editor.document().isUndoAvailable()
    editor.setPlainText('/*\nFROM')
    assert colors(1)[0][2] == expected['comment']
    editor.moveCursor(editor.textCursor().MoveOperation.EndOfBlock)
    editor.insertPlainText('*/')
    app.processEvents()
    assert colors(1)[0][2] == expected['keyword']


def test_tab_writes_spaces():
    """The Tab key indents with two spaces, in a single step to undo."""
    app = QApplication.instance() or QApplication([])
    editor = QueryText('a\tb')
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == '  a\tb'  # The other tabs are kept.
    editor.undo()
    assert editor.toPlainText() == 'a\tb'
    editor.selectAll()
    QTest.keyClick(editor, Qt.Key.Key_Tab)
    assert editor.toPlainText() == '  '
    QTest.keyClick(editor, Qt.Key.Key_Tab,
                   Qt.KeyboardModifier.ControlModifier)
    assert editor.toPlainText() == '  '
    assert app is not None
