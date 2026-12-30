"""Exercise the four BIL-109 pairs and mixed installations. Trusted Git trees only."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

TOOLS = Path(__file__).resolve().parent
REVISIONS = {
    "base": ("1fdde5070f394c5030ea9e6e0a4ec09eb7b22558", "5ab8c7ff1a2856f4628029a365eb75055c3160c5"),
    "audit": ("871513b9a8e6cdff064c30e4e54336be434804c9", "4d9008216e7ed5c2935e26d544600501fb35f2a4"),
    "candidate": ("abf98b4072dcbe60890704141e99f7dabd909553", "67a6fd3ff43a670856be14388dd490e3db1d2b86"),
    "merged": ("HEAD", "HEAD"),
}


def run(*args):
    subprocess.run(args, check=True, timeout=90)


def cell(mcp, delta, *wheels):
    # Earlier builds share version 0.1.0. Check the actual installed code.
    import kiwix_mcp
    import kiwix_delta
    for module, wheel in zip((kiwix_mcp, kiwix_delta), wheels, strict=True):
        root = Path(module.__file__).parent
        assert root.is_relative_to(sys.prefix)
        with zipfile.ZipFile(wheel) as package:
            installed = {path.relative_to(root.parent).as_posix(): path.read_bytes()
                         for path in root.rglob("*.py")}
            expected = {name: package.read(name) for name in package.namelist()
                        if name.startswith(module.__name__ + "/") and name.endswith(".py")}
            assert installed == expected and installed

    sys.path.insert(0, str(TOOLS))
    from offline_probe import stdio
    supports_reader = {"candidate", "merged"}
    supports_listing = {"audit", "merged"}
    overlay = mcp not in supports_reader or delta in supports_reader
    combined = overlay and mcp in supports_listing and delta in supports_listing
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        db = work / "test.db"
        notes = work / "notes"
        notes.mkdir()
        (notes / "guide.md").write_text("# Observatory\n\nThe telescope is in cabinet seven.\n")
        cli = Path(sys.executable).parent / "kiwix-delta"
        result = subprocess.check_output([cli, "--db", db, "sync-local", notes, "--json"], timeout=10)
        assert json.loads(result)["updated"] == 1
        digest = hashlib.sha256(db.read_bytes()).digest()
        from kiwix_mcp import server
        os.environ["KIWIX_DELTA_DB"] = str(db)
        client = server._build_overlay_client(server._base_client)
        assert hasattr(client, "store") == overlay
        if overlay:
            with client.store as store:
                query_only = store._conn.execute("PRAGMA query_only").fetchone()[0]
                assert bool(query_only) == (mcp in supports_reader)
        asyncio.run(stdio(work, db, expect_delta=overlay, combined=combined))
        if mcp in supports_reader:
            assert hashlib.sha256(db.read_bytes()).digest() == digest
    print(mcp, delta, "overlay" if overlay else "ZIM-only", "combined" if combined else "-", flush=True)


def matrix(delta):
    repos = (TOOLS.parent, Path(delta).resolve())
    os.environ.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_LINK_MODE="copy", KIWIX_DELTA_DB="none")
    for key in ("PYTHONPATH", "KIWIX_BASE_URL", "KIWIX_BASE_URLS", "KIWIX_BOOK", "KIWIX_ARCHIVE_URL"):
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        env = root / "env"
        py = env / "bin/python"
        run("uv", "venv", "--python", os.environ.get("TEST_PYTHON", "3.12"), env)
        wheels = {}
        for name, refs in REVISIONS.items():
            for index, (repo, ref) in enumerate(zip(repos, refs, strict=True)):
                target = root / f"{name}-{index}"
                target.mkdir()
                sha = subprocess.check_output(["git", "rev-parse", "--verify", ref + "^{commit}"],
                                              cwd=repo, text=True).strip()
                print(name, index, sha, file=sys.stderr)
                run("git", "-C", repo, "archive", "--output", root / "src.tar", sha)
                run("tar", "-xf", root / "src.tar", "-C", target)
                run("uv", "build", "--python", py, "--wheel", "--out-dir", target / "dist", target)
                wheels[name, index], = (target / "dist").glob("*.whl")
        # These revisions share one runtime lock. Refuse to compare if it changes.
        assert len({(root / f"{name}-0/uv.lock").read_bytes().replace(b'name = "kiwix-mcp"\nversion = "0.1.1"', b'name = "kiwix-mcp"\nversion = "0.1.0"') for name in REVISIONS}) == 1
        os.environ["UV_PROJECT_ENVIRONMENT"] = str(env)
        run("uv", "sync", "--project", root / "merged-0", "--python", py, "--locked", "--no-install-project")
        pairs = [(m, d) for m in REVISIONS for d in REVISIONS]
        for m, d in pairs + [("audit", "audit"), ("merged", "merged")]:
            pair = wheels[m, 0], wheels[d, 1]
            run("uv", "pip", "install", "--python", py, "--no-index", "--no-deps", "--reinstall", *pair)
            run("uv", "pip", "check", "--python", py)
            run(py, "-I", Path(__file__).resolve(), "--cell", m, d, *pair)
            if m == d:
                run(py, "-I", TOOLS / "recovery_probe.py")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions for verification")
    if len(sys.argv) == 6 and sys.argv[1] == "--cell":
        cell(*sys.argv[2:])
    elif len(sys.argv) == 2:
        matrix(sys.argv[1])
    else:
        raise SystemExit("usage: verify_matrix.py DELTA_REPO")
