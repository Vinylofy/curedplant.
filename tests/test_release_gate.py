import pytest
from scripts.monitoring import release_gate as gate


def test_counts():
    assert gate.comparable(1000, 950)
    assert not gate.comparable(1000, 949)
    assert not gate.comparable(20000, 19499)
    with pytest.raises(ValueError):
        gate.comparable(0, 0)


def test_release(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    remote = str(tmp_path / "remote.git")
    monkeypatch.setattr(gate, "REMOTE", remote)
    g = gate.git
    g("init", "--bare", remote)
    g("init", "-b", "main", "work")
    monkeypatch.chdir("work")
    g("config", "user.name", "test")
    g("config", "user.email", "test@example.invalid")
    g("remote", "add", "origin", remote)
    source = gate.Path("scripts/workers/testshop.py")
    source.parent.mkdir(parents=True)
    source.write_text("selector = '.old'\n")
    g("add", ".")
    g("commit", "-m", "base")
    g("push", "origin", "main")
    source.write_text("selector = '.new'\n")
    gate.Path("tests").mkdir()
    gate.Path("tests/test_shop.py").write_text("def test_selector(): pass\n")
    g("add", ".")
    g("commit", "-m", "repair")
    sha = g("rev-parse", "HEAD")
    r = dict(sha=sha, shop="testshop", kind="price", low_risk=True, reproduced=True,
             tests_passed=True, read_only=True, quality_passed=True, same_scope=True,
             incident_current=True, no_active_run=True, baseline=100, dry_count=100,
             incident="1", baseline_run="2", test_log="tests", dry_log="dry")
    for key in ["tests_passed", "read_only", "low_risk", "incident_current", "no_active_run"]:
        with pytest.raises(ValueError):
            gate.release("push", dict(r, **{key: False}))
    gate.release("check", r)
    gate.release("push", r)
    assert g("ls-remote", "origin", "refs/heads/main").startswith(sha)
    with pytest.raises(ValueError):
        gate.release("push", r)
    gate.release("revert", dict(r, production_sha=sha, confirmed_regression=True, production_run="3"))
    assert g("rev-parse", "HEAD^{tree}") == g("rev-parse", "HEAD~2^{tree}")
    source.write_text("conn.rollback()\n")
    gate.Path("tests").mkdir(exist_ok=True)
    gate.Path("tests/test_shop.py").write_text("def test_db(): pass\n")
    g("add", ".")
    g("commit", "-m", "unsafe")
    with pytest.raises(ValueError, match="Sensitive"):
        gate.scope(g("rev-parse","HEAD^"),g("rev-parse","HEAD"),"testshop")
