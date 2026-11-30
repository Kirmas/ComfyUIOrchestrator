import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import soft_compact as sc


def _ev(**kw):
    return kw


def test_digest_shrinks_old_keeps_recent_and_drops_pictures():
    ev = [_ev(type="user", text="Make a crossbow", images=["a.jpg"])]
    for i in range(30):
        ev += [_ev(type="text", text=f"answer {i} " + "x" * 3000), _ev(type="tool_use"), _ev(type="user", text=f"q{i}")]
    ev.append(_ev(type="media", asset_id="abc", name="Front.png", caption="front"))
    d = sc.build_digest(ev)
    assert len(d) < sc.MAX_DIGEST_CHARS + 3000
    assert "Make a crossbow" in d and "q29" in d and "asset_id=abc" in d
    assert "x" * 3000 not in d
    assert "1 picture(s)" in d


def test_drop_last_user_and_empty():
    ev = [_ev(type="user", text="first"), _ev(type="text", text="hi"), _ev(type="user", text="LAST")]
    assert "LAST" not in sc.build_digest(ev, drop_last_user=True)
    assert sc.build_digest([_ev(type="status")]) == ""


def test_too_big_error():
    assert sc.is_too_big_error("FAILED_PRECONDITION (code 400): The message size (48136296 bytes) exceeds 30.000MB limit.")
    assert not sc.is_too_big_error("quota reached")
