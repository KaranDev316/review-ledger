"""``review-ledger triage comment``: one pull request comment per run, against a local fake GitHub API."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from review_ledger import cli, pr_comment

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples" / "records"
BOT = "github-actions[bot]"


class FakeGitHub:
    """Enough of the issue comments API to create, list, page and edit comments."""

    def __init__(self, *, refuse: int | None = None) -> None:
        self.comments: list[dict] = []
        self.requests: list[tuple[str, str, dict | None]] = []
        self.refuse = refuse
        self.next_id = 1000
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep the test output quiet
                pass

            def _answer(self, status: int, payload) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.requests.append((method, self.path, body))
                if self.headers.get("Authorization") != "Bearer test-token":
                    return self._answer(401, {"message": "Bad credentials"})
                if fake.refuse is not None and method != "GET":
                    return self._answer(fake.refuse, {"message": "Resource not accessible by integration"})
                listing = re.fullmatch(r"/repos/o/r/issues/7/comments\?per_page=100&page=(\d+)", self.path)
                if method == "GET" and listing:
                    page = int(listing[1])
                    return self._answer(200, fake.comments[(page - 1) * 100 : page * 100])
                if method == "POST" and self.path == "/repos/o/r/issues/7/comments":
                    fake.next_id += 1
                    made = {"id": fake.next_id, "user": {"login": BOT, "type": "Bot"}, "body": body["body"]}
                    fake.comments.append(made)
                    return self._answer(201, made)
                edit = re.fullmatch(r"/repos/o/r/issues/comments/(\d+)", self.path)
                if method == "PATCH" and edit:
                    for comment in fake.comments:
                        if comment["id"] == int(edit[1]):
                            comment["body"] = body["body"]
                            return self._answer(200, comment)
                return self._answer(404, {"message": "Not Found"})

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_PATCH(self) -> None:
                self._handle("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def writes(self) -> list[str]:
        return [method for method, _, _ in self.requests if method != "GET"]


@pytest.fixture
def github():
    fake = FakeGitHub()
    yield fake
    fake.close()


@pytest.fixture
def env(github, monkeypatch):
    environ = {"GITHUB_TOKEN": "test-token", "GITHUB_REPOSITORY": "o/r", "GITHUB_API_URL": github.url}
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    return environ


def example_report(tmp_path: Path) -> Path:
    out = tmp_path / "triage.json"
    assert cli.main([
        "triage", "triage", str(EXAMPLES / "REV-001.findings.md"), str(EXAMPLES / "CHK-001.checks.md"),
        "--json", str(out), "--md", str(tmp_path / "triage.md"),
    ]) == 0
    return out


def hostile_report(tmp_path: Path, claim: str, n: int = 1) -> Path:
    report = json.loads(example_report(tmp_path).read_text())
    row = report["rows"][0]
    report["rows"] = [{**row, "finding_id": f"F{i}", "claim": claim, "escalated": ["disagreement"]}
                      for i in range(n)]
    report["new_findings"] = []
    path = tmp_path / "hostile.json"
    path.write_text(json.dumps(report))
    return path


def run(*args: str) -> int:
    return cli.main(["triage", "comment", *args])


def test_first_run_creates_one_comment(tmp_path, github, env, capsys):
    report = example_report(tmp_path)
    assert run(str(report), "--pr", "7", "--ledger-url", "https://github.com/o/r/tree/main/reviews") == 0
    assert github.writes() == ["POST"]
    body = github.comments[0]["body"]
    assert body.startswith(pr_comment.marker("default") + "\n")
    assert "**4 escalated** for a person, 0 accepted" in body
    assert "| 0 | 1 | 1 | 2 | 1 |" in body
    assert "[the ledger](https://github.com/o/r/tree/main/reviews)" in body
    assert "created comment 1001 on pull request 7" in capsys.readouterr().out


def test_next_run_updates_the_same_comment(tmp_path, github, env, capsys):
    report = example_report(tmp_path)
    assert run(str(report), "--pr", "7") == 0
    assert run(str(report), "--pr", "7") == 0
    assert "unchanged comment 1001" in capsys.readouterr().out
    assert run(str(report), "--pr", "7", "--ledger-url", "https://example.org/ledger") == 0
    assert github.writes() == ["POST", "PATCH"]
    assert len(github.comments) == 1
    assert "https://example.org/ledger" in github.comments[0]["body"]
    assert "updated comment 1001" in capsys.readouterr().out


def test_finds_its_comment_on_a_later_page_and_ignores_copies_by_others(tmp_path, github, env):
    marker = pr_comment.marker("default")
    github.comments = [{"id": n, "user": {"login": "someone"}, "body": "chat"} for n in range(1, 151)]
    github.comments[3]["body"] = marker + "\nfake summary by a person"
    github.comments.append({"id": 500, "user": {"login": BOT}, "body": marker + "\nold"})
    assert run(str(example_report(tmp_path)), "--pr", "7") == 0
    assert github.writes() == ["PATCH"]
    assert github.requests[-1][1] == "/repos/o/r/issues/comments/500"
    assert github.comments[3]["body"] == marker + "\nfake summary by a person"


def test_another_key_gets_its_own_comment(tmp_path, github, env):
    report = str(example_report(tmp_path))
    assert run(report, "--pr", "7") == 0
    assert run(report, "--pr", "7", "--key", "nightly") == 0
    assert github.writes() == ["POST", "POST"]
    assert run(report, "--pr", "7", "--key", "bad key") == 1


@pytest.mark.parametrize("status", [401, 403, 404])
def test_no_permission_posts_nothing_and_exits_3(tmp_path, env, status, capsys):
    fake = FakeGitHub(refuse=status)
    try:
        code = run(str(example_report(tmp_path)), "--pr", "7", "--api-url", fake.url)
    finally:
        fake.close()
    assert code == pr_comment.EXIT_NO_PERMISSION == 3
    assert fake.comments == []
    err = capsys.readouterr().err
    assert "read-only token" in err and "nothing was posted" in err


def test_missing_token_is_an_error(tmp_path, github, env, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    assert run(str(example_report(tmp_path)), "--pr", "7") == 1
    assert github.requests == []


def test_dry_run_and_bad_input_send_nothing(tmp_path, github, env, capsys):
    report = example_report(tmp_path)
    assert run(str(report), "--dry-run") == 0
    assert capsys.readouterr().out.startswith(pr_comment.marker("default"))
    not_a_report = tmp_path / "x.json"
    not_a_report.write_text('{"schema": "review-findings/1"}')
    assert run(str(not_a_report), "--pr", "7") == 1
    assert run(str(report)) == 1  # no --pr
    assert run(str(report), "--pr", "7", "--ledger-url", "javascript:alert(1)") == 1
    assert run(str(report), "--pr", "7", "--ledger-url", "https://x.org/a) [b](https://evil") == 1
    assert run(str(report), "--pr", "7", "--api-url", "http://api.example.org") == 1
    assert github.requests == []


def test_model_text_stays_inside_a_code_span(tmp_path, github, env):
    claim = (
        "@octocat @org/team #12 owner/repo#3 GH-4 www.example.com a@b.org :tada: $x^2$ "
        "<img src=x> [click](https://evil.example) ![p](https://evil.example/p.png) a`b | c"
    )
    assert run(str(hostile_report(tmp_path, claim)), "--pr", "7") == 0
    body = github.comments[0]["body"]
    row = next(line for line in body.splitlines() if line.startswith("| `REV-001` | `F0` "))
    cells = re.split(r"(?<!\\)\|", row.strip())[1:-1]
    assert len(cells) == 6, cells
    claim_cell = cells[4].strip()
    # One code span: GitHub links, mentions and renders nothing inside it.
    assert claim_cell.startswith("`") and claim_cell.endswith("`") and claim_cell.count("`") == 2
    assert "@octocat" in claim_cell and "a'b \\| c" in claim_cell
    assert "&#" not in row  # no entities, which GitHub would decode before linking


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "A" * 36,
        "AKIA" + "B" * 16,
        'api_key = "' + "C" * 32 + '"',
    ],
)
def test_secrets_are_redacted_before_shortening(tmp_path, secret):
    # The secret starts just before the cut, so shortening first would leave half of it readable.
    claim = "x" * (pr_comment.MAX_CLAIM - 10) + " " + secret
    report = hostile_report(tmp_path, claim)
    body = pr_comment.render_summary(pr_comment.load_reports([report]))
    assert secret[:12] not in body and secret[-8:] not in body
    short = pr_comment.render_summary(pr_comment.load_reports([hostile_report(tmp_path, secret)]))
    assert "[REDACTED]" in short and secret not in short


@pytest.mark.parametrize("status", [301, 307, 204])
def test_a_redirect_or_empty_answer_is_not_success(tmp_path, env, status, capsys):
    calls = []

    def transport(method, url, headers, data):
        calls.append(method)
        if method == "GET":
            return 200, b"[]"
        return status, b""

    args = cli.build_parser().parse_args(["triage", "comment", str(example_report(tmp_path)), "--pr", "7"])
    code = pr_comment.dispatch(args, environ=env, transport=transport)
    out = capsys.readouterr()
    # 204 is a success code, but no comment came back: that is not a confirmed post either.
    assert code == 1 and "created" not in out.out
    assert ("did not confirm" in out.err) if status == 204 else ("HTTP" in out.err)
    assert calls == ["GET", "POST"]


@pytest.mark.parametrize(
    "change",
    [
        {"counts": {"accepted": [1], "escalated": 0}},
        {"counts": {"accepted": 0, "escalated": "2"}},
        {"new_findings": 5},
        {"findings_review": ["x"]},
        {"rows": [{"severity": ["high"], "escalated": ["x"]}]},
    ],
)
def test_wrong_types_give_a_clean_error(tmp_path, change, capsys):
    report = json.loads(example_report(tmp_path).read_text())
    for key, value in change.items():
        if key == "counts":
            report["counts"].update(value)
        else:
            report[key] = value
    path = tmp_path / "typed.json"
    path.write_text(json.dumps(report))
    capsys.readouterr()
    code = run(str(path), "--dry-run")
    err = capsys.readouterr().err
    assert "Traceback" not in err
    if "rows" in change:
        assert code == 0  # a severity of the wrong type is simply not counted
    else:
        assert code == 1 and "wrong type" in err


def test_too_long_text_is_cut_to_fit_one_comment(tmp_path, github, env):
    assert run(str(hostile_report(tmp_path, "x" * 5000, n=300)), "--pr", "7") == 0
    body = github.comments[0]["body"]
    assert len(body) <= pr_comment.MAX_BODY
    assert "x" * pr_comment.MAX_CLAIM not in body
    assert f"{300 - pr_comment.MAX_LISTED} more escalated findings are not shown here." in body
    small = pr_comment.render_summary(
        pr_comment.load_reports([tmp_path / "hostile.json"]), max_body=3000
    )
    assert len(small) <= 3000
    assert "more escalated findings are not shown here." in small


def test_several_reports_are_added_up(tmp_path):
    report = example_report(tmp_path)
    body = pr_comment.render_summary(pr_comment.load_reports([report, report]))
    assert "2 triage reports, 10 findings: **8 escalated**" in body
    assert "| 0 | 2 | 2 | 4 | 2 |" in body


def test_escalation_reasons_are_joined_in_why_column(tmp_path):
    report = json.loads(hostile_report(tmp_path, "review claim").read_text())
    report["rows"][0]["escalated"] = ["disagreement", "decision relevant"]
    path = tmp_path / "reasons.json"
    path.write_text(json.dumps(report))
    body = pr_comment.render_summary(pr_comment.load_reports([path]))
    row = next(line for line in body.splitlines() if line.startswith("| `REV-001` | `F0` "))
    assert row.endswith("| `disagreement; decision relevant` |")


def test_nonzero_accepted_counts_are_added_across_reports(tmp_path):
    report = json.loads(example_report(tmp_path).read_text())
    paths = []
    for n in (2, 3):
        report["counts"]["accepted"] = n
        path = tmp_path / f"accepted-{n}.json"
        path.write_text(json.dumps(report))
        paths.append(path)
    body = pr_comment.render_summary(pr_comment.load_reports(paths))
    assert "5 accepted (both readers agree; not verified)." in body


def test_truncation_keeps_listed_rows(tmp_path, monkeypatch):
    report = hostile_report(tmp_path, "example claim", n=3)
    monkeypatch.setattr(pr_comment, "MAX_LISTED", 2)
    body = pr_comment.render_summary(pr_comment.load_reports([report]))
    assert "| Review | Id | Severity | Where | Claim | Why |" in body
    assert "| `REV-001` | `F0` |" in body
    assert "| `REV-001` | `F1` |" in body
    assert "| `REV-001` | `F2` |" not in body
    assert "1 more escalated findings are not shown here." in body


def test_control_character_in_claim_is_replaced(tmp_path):
    report = hostile_report(tmp_path, "left\x01right")
    body = pr_comment.render_summary(pr_comment.load_reports([report]))
    assert "`left\ufffdright`" in body
    assert "\x01" not in body


def test_command_is_listed_under_triage(capsys):
    with pytest.raises(SystemExit):
        cli.main(["triage", "--help"])
    assert "comment" in capsys.readouterr().out


def test_example_workflow_is_pinned_least_privilege_and_skips_forks():
    yaml = pytest.importorskip("yaml")
    path = REPO / "examples" / "workflows" / "review-comment.yml"
    text = path.read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["comment"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert job["if"] == "github.event.pull_request.head.repo.full_name == github.repository"
    assert "pull_request_target" not in text and "${{ secrets." not in text
    for step in job["steps"]:
        if "uses" in step:
            revision = step["uses"].split("@")[1]
            assert len(revision) == 40 and int(revision, 16)
            if step["uses"].startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] == "false"


def test_earlier_comment_on_first_page_survives_later_pages(tmp_path, github, env):
    marker = pr_comment.marker("default")
    github.comments = [{"id": 501, "user": {"login": BOT}, "body": marker + "\nold"}]
    github.comments += [{"id": n, "user": {"login": "someone"}, "body": "chat"} for n in range(1, 151)]
    assert run(str(example_report(tmp_path)), "--pr", "7") == 0
    assert github.writes() == ["PATCH"]
    assert github.requests[-1][1] == "/repos/o/r/issues/comments/501"


def test_github_api_url_must_use_https_except_loopback():
    def transport(method: str, url: str, headers: dict, data: bytes | None) -> tuple[int, bytes]:
        return 200, b"[]"

    with pytest.raises(pr_comment.CommentError, match="must use https"):
        pr_comment.GitHub("http://api.example.org", "o/r", "test-token", transport)
    client = pr_comment.GitHub("https://api.github.com", "o/r", "test-token", transport)
    assert client.base == "https://api.github.com"
    loopback = pr_comment.GitHub("http://127.0.0.1:8080", "o/r", "test-token", transport)
    assert loopback.base == "http://127.0.0.1:8080"


def test_github_api_url_strips_trailing_slashes():
    seen: list[str] = []

    def transport(method: str, url: str, headers: dict, data: bytes | None) -> tuple[int, bytes]:
        seen.append(url)
        return 200, b"[]"

    client = pr_comment.GitHub("https://api.github.com///", "o/r", "test-token", transport)
    assert client.base == "https://api.github.com"
    assert client.comments(7) == []
    assert seen == ["https://api.github.com/repos/o/r/issues/7/comments?per_page=100&page=1"]


def test_urllib_transport_sets_a_bounded_timeout(monkeypatch):
    seen: dict[str, object] = {}

    class Response:
        status = 200

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def read(self) -> bytes:
            return b"{}"

    def fake_urlopen(request: object, timeout: object = None) -> Response:
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr(pr_comment.urllib.request, "urlopen", fake_urlopen)
    assert pr_comment._urllib_transport("GET", "https://api.github.com", {}, None) == (200, b"{}")
    assert seen["timeout"] == 30
