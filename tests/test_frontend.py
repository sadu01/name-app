from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class IdCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.tags = set()

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.ids.update(value for key, value in attrs if key == "id")


def test_frontend_keeps_public_blog_crud_without_authentication():
    html = (ROOT / "frontend" / "index.html").read_text()
    script = (ROOT / "frontend" / "script.js").read_text()
    parser = IdCollector()
    parser.feed(html)

    assert {"blogForm", "blogList", "detailsUpdateBtn", "detailsDeleteBtn"} <= parser.ids
    assert "form" in parser.tags
    assert not {
        "loginForm",
        "registerForm",
        "logoutBtn",
        "currentUser",
        "mobileNumberForm",
    } & parser.ids
    assert "http://127.0.0.1:8000" in script
    assert "apiRequest(path" in script
    assert "authenticatedRequest" not in script
    assert "Authorization" not in script
    assert "Bearer " not in script
    assert "/login" not in script
    assert "/register" not in script
    assert "/logout" not in script
    assert "/refresh" not in script
    assert "/csrf" not in script
    assert "credentials" not in script
    assert "currentUser" not in script
    assert "localStorage" not in script
    assert "sessionStorage" not in script
