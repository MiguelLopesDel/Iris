from scripts.security import pre_push_check


def test_new_branch_scan_excludes_commits_already_on_target_remote(monkeypatch):
    local_sha = "a" * 40
    remote_ref = "refs/remotes/origin/main"
    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[0] == "for-each-ref":
            return f"{remote_ref}\n"
        if args[0] == "rev-list":
            return "new-commit\n"
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(pre_push_check, "git", fake_git)
    update = f"refs/heads/feature {local_sha} refs/heads/feature {pre_push_check.ZERO_SHA}"

    assert pre_push_check.pushed_commits([update], "origin") == ["new-commit"]
    assert ("rev-list", local_sha, "--not", remote_ref) in calls


def test_new_branch_without_remote_tracking_refs_scans_full_history(monkeypatch):
    local_sha = "b" * 40
    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[0] == "for-each-ref":
            return ""
        if args[0] == "rev-list":
            return "ancestor\nnew-commit\n"
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(pre_push_check, "git", fake_git)
    update = f"refs/heads/feature {local_sha} refs/heads/feature {pre_push_check.ZERO_SHA}"

    assert pre_push_check.pushed_commits([update], "origin") == ["ancestor", "new-commit"]
    assert ("rev-list", local_sha) in calls


def _fake_remotes(monkeypatch, config: str):
    def fake_git(*args):
        if args == ("remote",):
            return "origin\nupstream\n"
        if args[:2] == ("config", "--get-regexp"):
            return config
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(pre_push_check, "git", fake_git)


def test_a_push_to_a_url_uses_the_remote_configured_with_that_url(monkeypatch):
    _fake_remotes(
        monkeypatch,
        "remote.origin.url https://github.com/owner/Iris.git\n"
        "remote.upstream.url https://github.com/other/Iris.git\n",
    )
    url = "https://github.com/owner/Iris"
    assert pre_push_check.resolve_remote(url, url) == "origin"
    assert pre_push_check.resolve_remote("https://github.com/other/Iris.git/", None) == "upstream"


def test_a_push_url_also_matches(monkeypatch):
    _fake_remotes(monkeypatch, "remote.origin.url git@x:o/r.git\nremote.origin.pushurl https://x/o/r.git\n")
    assert pre_push_check.resolve_remote("https://x/o/r.git", "https://x/o/r.git") == "origin"


def test_a_named_remote_and_an_unknown_url_are_kept(monkeypatch):
    _fake_remotes(monkeypatch, "remote.origin.url https://github.com/owner/Iris.git\n")
    assert pre_push_check.resolve_remote("upstream", "https://anything") == "upstream"
    unknown = "https://example.com/elsewhere.git"
    assert pre_push_check.resolve_remote(unknown, unknown) == unknown
