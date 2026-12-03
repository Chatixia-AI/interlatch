"""A lesson this computer retires after sharing its session reaches the hub: the project knowledge base's synthesis
(ladder.apply_synthesis) marks it superseded without touching the session's analyzed_at, which is all the hub answers
with, so push notes what it sent of each session's lessons (SentLessons) and sends the session again when they change.
Before, the hub kept the lesson as active for good."""

from interlatch.knowledge.ladder import apply_synthesis
from interlatch.sharing.push import SENT_LESSONS, push
from interlatch.storage.sqlite import connect

from test_hub import SPOKE_SID, _analyzed_on_spoke
from test_team import teamenv  # noqa: F401  (the fixture)


def _hub_lessons(conn) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT title, status FROM knowledge WHERE session_id = ?", (SPOKE_SID,))}


def _retire(spoke, fingerprint: str) -> None:
    sconn = connect(spoke.db_path)
    try:
        ids = {r[0]: r[1] for r in sconn.execute("SELECT fingerprint, id FROM knowledge WHERE session_id = ?", (SPOKE_SID,))}
        assert apply_synthesis(sconn, [{"id": ids[fingerprint], "by": ids["new"], "reason": "outdated"}],
                               set(ids.values()), retire=True) == [ids[fingerprint]]
        sconn.commit()
    finally:
        sconn.close()


def test_a_lesson_retired_after_it_was_shared_is_retired_on_the_hub(teamenv):  # noqa: F811
    conn, spoke, fake = teamenv["conn"], teamenv["spoke"], teamenv["fake"]
    _analyzed_on_spoke(spoke, title="Mine", at="2026-12-02T00:00:00Z",
                       lessons=[("old", "project", "decision"), ("new", "project", "decision")])
    assert push(spoke).sent == 1
    assert _hub_lessons(conn) == {"lesson old": "active", "lesson new": "active"}

    _retire(spoke, "old")  # the knowledge base's rebuild: contradicted by a newer lesson
    report = push(spoke)
    assert not report.errors and report.sent == 1  # its analysis is the same; its lessons are not
    assert _hub_lessons(conn) == {"lesson old": "superseded", "lesson new": "active"}
    assert sorted(x["title"] for x in fake.lessons.values()) == ["lesson new"]  # the team's record drops it too

    report = push(spoke)
    assert report.sent == 0 and report.unchanged == 1  # sent once, not on every push


def test_the_first_push_with_this_sends_only_sessions_with_retired_lessons(teamenv):  # noqa: F811
    """No note yet (a computer that shared before this, or the file lost): an all-active session stays unchanged, one
    with a retired lesson goes once, as the hub may still show that lesson as active."""
    conn, spoke = teamenv["conn"], teamenv["spoke"]
    _analyzed_on_spoke(spoke, title="Mine", at="2026-12-02T00:00:00Z",
                       lessons=[("old", "project", "decision"), ("new", "project", "decision")])
    assert push(spoke).sent == 1
    (spoke.home / SENT_LESSONS).unlink()
    assert push(spoke).sent == 0

    _retire(spoke, "old")
    (spoke.home / SENT_LESSONS).unlink()  # retired before this computer kept notes
    assert push(spoke).sent == 1
    assert _hub_lessons(conn)["lesson old"] == "superseded"
    assert push(spoke).sent == 0


def test_notes_for_another_hub_are_not_used(teamenv, tmp_path):  # noqa: F811
    import json

    spoke = teamenv["spoke"]
    _analyzed_on_spoke(spoke, title="Mine", at="2026-12-02T00:00:00Z", lessons=[("new", "project", "decision")])
    assert push(spoke).sent == 1
    path = spoke.home / SENT_LESSONS
    notes = json.loads(path.read_text())
    assert notes["hub"] == spoke.hub_url and list(notes["sessions"]) == [SPOKE_SID]
    path.write_text(json.dumps({"hub": "https://other.example", "sessions": {SPOKE_SID: "stale"}}))
    assert push(spoke).sent == 0  # another hub's note is dropped, not compared: all active, so unchanged
    path.write_text("not json")
    assert push(spoke).sent == 0 and json.loads(path.read_text())["hub"] == spoke.hub_url
