"""A new API key stays on screen until the person says they have copied it (#66).

The page used to reload itself 10 seconds after creating a key, which wiped the
only copy.
"""

import re
from html.parser import HTMLParser

from app.routers.pages import templates


class _NewKeyDialog(HTMLParser):
    """Collects the tags inside #newKeyModal, and the page's inline script."""

    def __init__(self):
        super().__init__()
        self.modal, self.inside, self.depth = None, [], 0
        self.script, self._in_script = "", False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self._in_script = tag == "script"
        if self.depth:
            self.inside.append((tag, attrs))
            self.depth += tag == "div"
        elif attrs.get("id") == "newKeyModal":
            self.modal, self.depth = attrs, 1

    def handle_endtag(self, tag):
        self._in_script = False
        if self.depth and tag == "div":
            self.depth -= 1

    def handle_data(self, data):
        if self._in_script:
            self.script += data


def _page() -> _NewKeyDialog:
    page = _NewKeyDialog()
    page.feed(templates.env.get_template("admin/api_keys.html").render(
        user={"email": "a@b.c"}, api_keys=[], companies=[], message=None
    ))
    return page


def test_no_timer_reloads_the_page():
    script = _page().script
    assert "function createApiKey" in script
    assert not re.search(r"setTimeout\([^;]*(reload|location)", script)


def test_the_dialog_closes_only_through_done_and_done_waits_for_the_tick():
    page = _page()
    assert page.modal["data-bs-backdrop"] == "static"
    assert page.modal["data-bs-keyboard"] == "false"
    assert not [a for _, a in page.inside if "data-bs-dismiss" in a]

    by_id = {a["id"]: a for _, a in page.inside if "id" in a}
    assert "disabled" in by_id["newKeyDone"]
    assert "checked" not in by_id["keyCopied"]
