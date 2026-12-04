from __future__ import annotations

import json
import subprocess

from scripts.review_pilot_ocr import FrozenOCRDelegation, _git_data, _materialize_checkout


def test_frozen_ocr_checkout_restores_native_ancestry_without_repo_config_or_missing_assets(
    tmp_path,
):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.com",
                "-C",
                str(source),
                *args,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    git("init", "-q")
    (source / "code.py").write_text("value = 1\n")
    (source / "unchanged.png").write_bytes(b"\0binary")
    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")
    missing = git("rev-parse", "HEAD:unchanged.png")
    (source / "code.py").write_text("value = 2\n")
    git("commit", "-qam", "Intermediate")
    middle = git("rev-parse", "HEAD")
    (source / "code.py").write_text("value = 3\n")
    (source / ".opencodereview").mkdir()
    (source / ".opencodereview/rule.json").write_text('{"rule":"untrusted"}')
    (source / "external-link").symlink_to("../../../outside")
    git("add", ".")
    git("commit", "-qm", "Head")
    head = git("rev-parse", "HEAD")

    mirror = tmp_path / "repository.git"
    git("clone", "--bare", "--no-hardlinks", ".", str(mirror))
    (mirror / "objects" / missing[:2] / missing[2:]).unlink()
    (mirror / "shallow").write_text(f"{base}\n{head}\n")
    (mirror / "ocr-ancestry").mkdir()
    (mirror / "ocr-ancestry" / f"{base}-{head}.json").write_text(
        json.dumps({"base": base, "head": head, "open": [middle, head], "shallow": [base]})
    )

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    env = FrozenOCRDelegation("ocr", "", 10, 5)._env("never-forward-credentials", checkout)
    _materialize_checkout(checkout, env, 10, mirror, base, head)
    assert _git_data(checkout, env, 10, "merge-base", base, head).decode().strip() == base
    assert _git_data(checkout, env, 10, "remote") == b""
    assert (checkout / ".git/shallow").read_text() == f"{base}\n"
    assert (checkout / "code.py").read_text() == "value = 3\n"
    assert not (checkout / ".opencodereview").exists()
    assert not (checkout / "external-link").is_symlink()
    assert not (checkout / "unchanged.png").exists()
    assert (mirror / "shallow").read_text() == f"{base}\n{head}\n"
    assert not any("never-forward-credentials" in value for value in env.values())
    assert env["GIT_ALLOW_PROTOCOL"] == ""
