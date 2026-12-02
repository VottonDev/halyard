"""Verify builds correct a populated SDK submodule at an older revision."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def run(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(args, cwd=cwd, env=env, text=True).strip()


with tempfile.TemporaryDirectory(prefix="halyard-pinned-sdk-") as temporary:
    base = Path(temporary)
    sdk = base / "sdk"
    sdk.mkdir()
    run("git", "init", "-q", cwd=sdk)
    run("git", "config", "user.name", "Halyard Test", cwd=sdk)
    run("git", "config", "user.email", "test@example.invalid", cwd=sdk)
    package = sdk / "client/js/package.json"
    package.parent.mkdir(parents=True)
    package.write_text('{"version":"pinned"}\n')
    run("git", "add", ".", cwd=sdk)
    run("git", "commit", "-qm", "Pinned SDK", cwd=sdk)
    pinned = run("git", "rev-parse", "HEAD", cwd=sdk)
    package.write_text('{"version":"other"}\n')
    run("git", "commit", "-qam", "Other SDK", cwd=sdk)
    other = run("git", "rev-parse", "HEAD", cwd=sdk)

    app = base / "halyard"
    app.mkdir()
    run("git", "init", "-q", cwd=app)
    run("git", "config", "user.name", "Halyard Test", cwd=app)
    run("git", "config", "user.email", "test@example.invalid", cwd=app)
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    run("git", "submodule", "add", "-q", str(sdk), "proton-sdk", cwd=app, env=env)
    run("git", "-C", "proton-sdk", "checkout", "-q", pinned, cwd=app)
    run("git", "add", ".", cwd=app)
    run("git", "commit", "-qm", "Pin SDK", cwd=app)
    run("git", "-C", "proton-sdk", "checkout", "-q", other, cwd=app)

    scripts = app / "scripts"
    scripts.mkdir()
    source = Path(__file__).resolve().parents[2] / "scripts/ensure-pinned-sdk.sh"
    target = scripts / source.name
    shutil.copy2(source, target)
    run(str(target), cwd=app, env=env)
    assert run("git", "-C", "proton-sdk", "rev-parse", "HEAD", cwd=app) == pinned
    print("Installer restored the pinned SDK from a populated stale submodule")
