"""Integration tests for `Theme.draft_failure_reason` (src/models/theme.py)
and its CLI surfacing in `digest show` (src/cli/digest.py).

A Draft Post failure (`DraftPostError`) used to only ever be logged to
stderr (src/pipeline/orchestrator.py's `_create_draft_post`) — the Theme
itself survived, but *why* its draft was missing was gone the moment the run
ended. These tests lock in that the exception message now lands on
`theme.draft_failure_reason` instead, is queryable long after the run
finished, and is visible from `digest show` without needing direct DB
access.

`generate_draft_post` is stubbed at the `orchestrator_module` boundary
(same convention as tests/integration/test_digest_pipeline.py and
test_drilldown.py) rather than mocking the Anthropic client — the exact
wording of each of the 4 `DraftPostError` causes is already locked down by
tests/contract/test_claude_draft_post.py; what's under test here is that the
orchestrator correctly captures and persists *whatever* message
`generate_draft_post` raises with, not that it re-derives Claude's error
strings itself.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.agent.draft_post import DraftPostError, DraftPostResult
from src.agent.summarize import SummarizeInput, SummarizeResult
from src.cli import digest as digest_cli
from src.config import Config
from src.models.digest import Digest, DigestRunType
from src.models.draft_post import DraftPost
from src.models.theme import Theme
from src.models.topic import Topic, TopicStatus
from src.models.user import User
from src.pipeline import orchestrator as orchestrator_module
from src.pipeline.cluster import ThemeCandidate
from src.pipeline.fetch import AuthorMetadata, FetchResult, RawPost
from src.pipeline.filter import filter_posts
from src.pipeline.orchestrator import run_digest

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)

_MAX_LEN = orchestrator_module._DRAFT_FAILURE_REASON_MAX_LENGTH


def _config() -> Config:
    return Config(
        twitterapi_io_key="test-twitterapi-key",
        anthropic_api_key="test-anthropic-key",
        resend_api_key="test-resend-key",
        claude_model="claude-sonnet-5",
    )


def _clean_post(post_id: str, text: str, *, author: str | None = None) -> RawPost:
    """Resolves CLEAR_KEEP at Filter Tier 1 — established account, low
    velocity, no links/spam — deterministic without any embedding call."""
    return RawPost(
        x_post_id=post_id,
        author_handle=author or f"real_user_{post_id}",
        text=text,
        posted_at=NOW,
        author_metadata=AuthorMetadata(
            account_age_days=500, followers_count=5000, following_count=500, post_frequency=2.0
        ),
    )


def _seed_user(session) -> User:
    user = User(email="pilot@example.com", x_account_handle="pilot")
    session.add(user)
    session.flush()
    return user


def _seed_topic(session, user: User, name: str, *, first_tracked_days_ago: int = 30) -> Topic:
    topic = Topic(
        user_id=user.id,
        name=name,
        x_handles=[],
        status=TopicStatus.ACTIVE,
        first_tracked_at=datetime.now(UTC) - timedelta(days=first_tracked_days_ago),
    )
    session.add(topic)
    session.flush()
    return topic


def _fetch_stub(results: dict[str, list[RawPost]]):
    def fake(name, x_handles, **kwargs):
        return FetchResult(posts=results[name], error=None)

    return fake


def _single_group_cluster(posts: list[RawPost]) -> list[ThemeCandidate]:
    return [ThemeCandidate(posts=tuple(posts))] if posts else []


def _orthogonal_embed_fn(texts: list[str]) -> list[list[float]]:
    n = len(texts)
    return [[1.0 if i == j else 0.0 for i in range(n)] for j in range(n)]


def _fake_summarize(data: SummarizeInput, *, api_key, model) -> SummarizeResult:
    return SummarizeResult(
        summary=f"Summary for {data.topic_name} ({data.cluster_post_count} posts)",
        rationale=f"spike_ratio={data.spike_ratio}",
        confidence_score=75,
    )


@pytest.fixture(autouse=True)
def _hermetic_pipeline(monkeypatch):
    """Every stage but Draft Post runs deterministically for real/stubbed —
    each test sets `generate_draft_post` itself, since that's exactly what's
    under test here."""
    monkeypatch.setattr(
        orchestrator_module,
        "filter_posts",
        lambda posts: filter_posts(posts, embed_fn=_orthogonal_embed_fn),
    )
    monkeypatch.setattr(orchestrator_module, "cluster_posts", _single_group_cluster)
    monkeypatch.setattr(orchestrator_module, "summarize_theme", _fake_summarize)
    monkeypatch.setattr(
        orchestrator_module,
        "send_digest_completion_notification",
        lambda digest, user, *, api_key: False,
    )


def _run(db_session, monkeypatch, *, topic_name: str, posts: list[RawPost]) -> Theme:
    """Seed one user/topic, run the pipeline for it, and return the single
    resulting Theme."""
    user = _seed_user(db_session)
    topic = _seed_topic(db_session, user, topic_name)
    monkeypatch.setattr(
        orchestrator_module, "get_fetch_provider", lambda **_: _fetch_stub({topic_name: posts})
    )

    run_digest(db_session, user, [topic], run_type=DigestRunType.ON_DEMAND, config=_config())

    return db_session.execute(select(Theme)).scalars().one()


def test_successful_draft_leaves_draft_failure_reason_none(db_session, monkeypatch):
    monkeypatch.setattr(
        orchestrator_module,
        "generate_draft_post",
        lambda data, *, api_key, model: DraftPostResult(draft_text=f"Draft: {data.theme_summary}"),
    )

    posts = [_clean_post(str(i), f"Distinct post number {i} about AAPL") for i in range(4)]
    theme = _run(db_session, monkeypatch, topic_name="AAPL", posts=posts)

    assert theme.draft_failure_reason is None
    draft = db_session.execute(select(DraftPost).where(DraftPost.theme_id == theme.id)).scalar_one()
    assert draft.draft_text == f"Draft: {theme.summary}"


# The 4 DraftPostError causes (src/agent/draft_post.py) — "empty draft_text"
# and "still over the 280-char limit after correction attempts" are grouped
# as one case (both are the terminal "unfixable length/content" branch of
# the same length-correction loop).
_CAUSES = {
    "persistent_api_failure": "Claude Draft Post request failed: connection reset",
    "missing_tool_call": "Claude did not return the expected tool call: [TextBlock(text='oops')]",
    "malformed_tool_input": "Malformed Draft Post tool input: {'draft_text': None}",
    "length_correction_exhausted": (
        "draft_text still exceeds the 280-character X post limit after 2 correction attempt(s): 301"
    ),
}


@pytest.mark.parametrize("cause", sorted(_CAUSES), ids=sorted(_CAUSES))
def test_draft_post_error_populates_draft_failure_reason(db_session, monkeypatch, cause):
    message = _CAUSES[cause]

    def _raise(data, *, api_key, model):
        raise DraftPostError(message)

    monkeypatch.setattr(orchestrator_module, "generate_draft_post", _raise)

    posts = [_clean_post(str(i), f"Distinct post number {i} about AAPL") for i in range(4)]
    theme = _run(db_session, monkeypatch, topic_name="AAPL", posts=posts)

    assert theme.draft_failure_reason == message
    draft = db_session.execute(
        select(DraftPost).where(DraftPost.theme_id == theme.id)
    ).scalar_one_or_none()
    assert draft is None


def test_truncates_overlong_exception_message_to_column_width(db_session, monkeypatch):
    overlong_message = "Malformed Draft Post tool input: " + ("x" * 600)

    def _raise(data, *, api_key, model):
        raise DraftPostError(overlong_message)

    monkeypatch.setattr(orchestrator_module, "generate_draft_post", _raise)

    posts = [_clean_post(str(i), f"Distinct post number {i} about AAPL") for i in range(4)]
    theme = _run(db_session, monkeypatch, topic_name="AAPL", posts=posts)

    assert theme.draft_failure_reason == overlong_message[:_MAX_LEN]
    assert len(theme.draft_failure_reason) == _MAX_LEN


def test_existing_and_successful_theme_rows_unaffected(db_session, monkeypatch):
    """A run with both a successful and a failed theme: the successful
    theme's own fields and its DraftPost are untouched by the failure of an
    unrelated theme, and vice versa — this isn't a global run-level flag."""
    user = _seed_user(db_session)
    ok_topic = _seed_topic(db_session, user, "AAPL")
    fail_topic = _seed_topic(db_session, user, "MSFT")

    ok_posts = [_clean_post(f"ok-{i}", f"Distinct post number {i} about AAPL") for i in range(4)]
    fail_posts = [_clean_post(f"bad-{i}", f"Distinct post number {i} about MSFT") for i in range(4)]
    monkeypatch.setattr(
        orchestrator_module,
        "get_fetch_provider",
        lambda **_: _fetch_stub({"AAPL": ok_posts, "MSFT": fail_posts}),
    )

    failure_message = "Claude Draft Post request failed: connection reset"

    def _draft(data, *, api_key, model):
        if data.topic_name == "MSFT":
            raise DraftPostError(failure_message)
        return DraftPostResult(draft_text=f"Draft: {data.theme_summary}")

    monkeypatch.setattr(orchestrator_module, "generate_draft_post", _draft)

    run_digest(
        db_session, user, [ok_topic, fail_topic], run_type=DigestRunType.ON_DEMAND, config=_config()
    )

    all_themes = db_session.execute(select(Theme)).scalars().all()
    ok_theme = next(t for t in all_themes if t.summary.startswith("Summary for AAPL"))
    fail_theme = next(t for t in all_themes if t.summary.startswith("Summary for MSFT"))

    assert ok_theme.draft_failure_reason is None
    assert ok_theme.confidence_score == 75
    ok_draft = db_session.execute(
        select(DraftPost).where(DraftPost.theme_id == ok_theme.id)
    ).scalar_one()
    assert ok_draft.draft_text.startswith("Draft:")

    assert fail_theme.draft_failure_reason == failure_message
    assert fail_theme.confidence_score == 75  # Summarize itself still ran fine
    assert (
        db_session.execute(
            select(DraftPost).where(DraftPost.theme_id == fail_theme.id)
        ).scalar_one_or_none()
        is None
    )


# --- CLI: `digest show` surfaces a missing draft's reason -------------------


def _run_cli(db_session, argv: list[str], monkeypatch) -> int:
    @contextmanager
    def fake_get_session():
        yield db_session

    monkeypatch.setattr(digest_cli, "get_session", fake_get_session)
    monkeypatch.setattr(digest_cli, "load_config", lambda: _config())
    return digest_cli.main(argv)


def test_digest_show_surfaces_draft_failure_reason_for_a_missing_draft(
    db_session, monkeypatch, capsys
):
    message = "Claude did not return the expected tool call: [TextBlock(text='oops')]"

    def _raise(data, *, api_key, model):
        raise DraftPostError(message)

    monkeypatch.setattr(orchestrator_module, "generate_draft_post", _raise)

    user = _seed_user(db_session)
    _seed_topic(db_session, user, "AAPL")
    posts = [_clean_post(str(i), f"Distinct post number {i} about AAPL") for i in range(4)]
    monkeypatch.setattr(
        orchestrator_module, "get_fetch_provider", lambda **_: _fetch_stub({"AAPL": posts})
    )

    exit_code = _run_cli(db_session, ["run", "--topic", "AAPL"], monkeypatch)
    assert exit_code == 0
    capsys.readouterr()

    digest_id = db_session.execute(select(Digest)).scalars().one().id

    # Default view.
    exit_code = _run_cli(db_session, ["show", str(digest_id)], monkeypatch)
    assert exit_code == 0
    default_out = capsys.readouterr().out
    assert f"draft:     none — generation failed ({message})" in default_out

    # --full view carries the same line.
    exit_code = _run_cli(db_session, ["show", str(digest_id), "--full"], monkeypatch)
    assert exit_code == 0
    full_out = capsys.readouterr().out
    assert f"draft:     none — generation failed ({message})" in full_out


def test_digest_show_reports_missing_draft_with_no_reason_recorded_for_legacy_rows(
    db_session, monkeypatch, capsys
):
    """A Theme whose DraftPost failed before this column existed has
    `draft_failure_reason is None` — `digest show` must still flag the
    missing draft, with an explicit fallback rather than printing `None` or
    silently showing nothing."""
    monkeypatch.setattr(
        orchestrator_module,
        "generate_draft_post",
        lambda data, *, api_key, model: DraftPostResult(draft_text=f"Draft: {data.theme_summary}"),
    )
    user = _seed_user(db_session)
    _seed_topic(db_session, user, "AAPL")
    posts = [_clean_post(str(i), f"Distinct post number {i} about AAPL") for i in range(4)]
    monkeypatch.setattr(
        orchestrator_module, "get_fetch_provider", lambda **_: _fetch_stub({"AAPL": posts})
    )

    exit_code = _run_cli(db_session, ["run", "--topic", "AAPL"], monkeypatch)
    assert exit_code == 0
    capsys.readouterr()

    # Simulate a legacy failure recorded before draft_failure_reason existed:
    # drop the DraftPost row this run created and leave the reason unset.
    theme = db_session.execute(select(Theme)).scalars().one()
    draft = db_session.execute(select(DraftPost).where(DraftPost.theme_id == theme.id)).scalar_one()
    db_session.delete(draft)
    db_session.flush()

    digest_id = db_session.execute(select(Digest)).scalars().one().id
    exit_code = _run_cli(db_session, ["show", str(digest_id)], monkeypatch)
    assert exit_code == 0
    out = capsys.readouterr().out
    assert (
        "draft:     none — generation failed (no failure reason recorded (pre-dates auditing))"
        in out
    )
