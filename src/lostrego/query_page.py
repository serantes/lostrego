"""Tab with a query: its editor and its result."""

from .editor import QueryEdit
from .widgets import GridModel, make_grid

MAX_TITLE_CHARS = 24


class QueryPage:
    """What each query has of its own; the buttons are shared."""

    def __init__(self, provider):
        """Create the widgets.

        Args:
            provider: Function that gives the suggestions of the editor.
        """
        self.edit = QueryEdit(provider)
        self.edit.setPlaceholderText(
            "SELECT key, value.name FROM people WHERE key PREFIX 'p:' "
            'LIMIT 50')
        self.model = GridModel()
        self.view = make_grid(self.model)
        self.model.setParent(self.view)
        self.result = None
        self.message = ''
        self.saved_name = ''  # Of the saved query it comes from.

    def text(self):
        """Text of the query."""
        return self.edit.toPlainText()

    def title(self):
        """Name of the tab: that of the saved query or its beginning."""
        title = self.saved_name or ' '.join(self.text()[:200].split())
        if len(title) > MAX_TITLE_CHARS:
            title = title[:MAX_TITLE_CHARS].rstrip() + '…'
        return title or 'New query'

    def show_result(self, result, rows):
        """Show a result, given its texts."""
        self.result = result
        self.model.load(result.columns, rows)

    def clear_result(self):
        """Forget the result, but not the query."""
        self.edit.hide_popup()
        self.result, self.message = None, ''
        self.model.load([], [])

    def delete(self):
        """Delete the widgets."""
        # The list of suggestions belongs to the window once it is shown.
        for widget in (self.edit.popup, self.edit, self.view):
            widget.deleteLater()
