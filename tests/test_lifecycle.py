#!/usr/bin/env python3
"""Isolated sandbox lifecycle tests for install.sh (four-directory layout)."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "install.sh"
EXPECTED_CMDS = (
    "netretry",
    "git",
    "gh",
    "gitr",
    "ghr",
    "netretry-status",
    "github-switch-status",
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_release_archive(out_dir: Path, tag: str, *, mutate_fn=None) -> tuple[Path, Path]:
    stage = out_dir / f"stage-{tag}"
    pkg = stage / f"netretry-{tag}"
    pkg.mkdir(parents=True)
    for item in ("bin", "lib", "config", "docs", "pyproject.toml", "README.md", "LICENSE", "install.sh"):
        src = ROOT / item
        if not src.exists():
            continue
        dst = pkg / item
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                symlinks=False,
                ignore=shutil.ignore_patterns(".git", "tests", "__pycache__", ".DS_Store", ".env", "config.env", "*.pyc"),
            )
        else:
            shutil.copy2(src, dst)
    (pkg / "VERSION").write_text(f"{tag}\n", encoding="utf-8")
    if mutate_fn is not None:
        mutate_fn(pkg)
    archive = out_dir / f"netretry-{tag}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(pkg, arcname=f"netretry-{tag}")
    sums = out_dir / "SHA256SUMS.txt"
    sums.write_text(f"{_sha256(archive)}  {archive.name}\n", encoding="utf-8")
    shutil.rmtree(stage)
    return archive, sums


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.install_dir = self.base / "install"
        self.bin_dir = self.base / "bin"
        self.config_dir = self.base / "config"
        self.state_dir = self.base / "state"
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "NETRETRY_INSTALL_DIR": str(self.install_dir),
            "NETRETRY_BIN_DIR": str(self.bin_dir),
            "NETRETRY_CONFIG_DIR": str(self.config_dir),
            "NETRETRY_STATE_DIR": str(self.state_dir),
            "NETRETRY_PYTHON": sys.executable,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["bash", str(INSTALL_SH), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_status_when_not_installed_exits_zero(self):
        res = self._run("status")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("not installed", res.stdout)

    def test_install_from_local_and_all_seven_symlinks(self):
        # Place pre-existing git and gh to verify .pre-netretry backup + restore
        self.bin_dir.mkdir(parents=True)
        orig_git = self.bin_dir / "git"
        orig_git.write_text("#!/bin/sh\necho original-git\n", encoding="utf-8")
        orig_git.chmod(0o755)
        orig_gh = self.bin_dir / "gh"
        orig_gh.symlink_to("/bin/true")

        res = self._run("install", "--from-local", str(ROOT), "--version", "v0.1.0-local")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.1.0-local")
        for name in EXPECTED_CMDS:
            link = self.bin_dir / name
            self.assertTrue(link.is_symlink(), f"missing symlink {name}")
            target = os.readlink(link)
            if name == "github-switch-status":
                self.assertEqual(target, str(self.install_dir / "current" / "bin" / "netretry-status"))
            else:
                self.assertEqual(target, str(self.install_dir / "current" / "bin" / name))

        # Backups exist and preserve original entries
        self.assertIn("original-git", (self.bin_dir / "git.pre-netretry").read_text(encoding="utf-8"))
        self.assertEqual(os.readlink(self.bin_dir / "gh.pre-netretry"), "/bin/true")

        # Exclude .git and tests from installed release payload
        rel_dir = self.install_dir / "releases" / "v0.1.0-local"
        self.assertFalse((rel_dir / ".git").exists())
        self.assertFalse((rel_dir / "tests").exists())
        self.assertTrue((rel_dir / "VERSION").is_file())

        # Re-installing must not overwrite existing .pre-netretry backups
        reinst = self._run("install", "--from-local", str(ROOT), "--version", "v0.1.0-local", "--force")
        self.assertEqual(reinst.returncode, 0, reinst.stderr)
        self.assertIn("original-git", (self.bin_dir / "git.pre-netretry").read_text(encoding="utf-8"))

        # Installed netretry works from an unrelated directory
        cat = subprocess.run(
            [str(self.bin_dir / "netretry"), "catalog", "list", "--json"],
            cwd=str(self.base),
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cat.returncode, 0, cat.stderr)
        self.assertIn('"github"', cat.stdout)

        # Config and state dirs preserved by default uninstall, backups restored
        self.config_dir.mkdir(parents=True)
        (self.config_dir / "config.env").write_text("MAX_TRIES=4\n", encoding="utf-8")
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "marker").write_text("keep\n", encoding="utf-8")

        uninst = self._run("uninstall")
        self.assertEqual(uninst.returncode, 0, uninst.stderr)
        self.assertFalse(self.install_dir.exists())
        self.assertIn("original-git", (self.bin_dir / "git").read_text(encoding="utf-8"))
        self.assertEqual(os.readlink(self.bin_dir / "gh"), "/bin/true")
        for name in ("netretry", "gitr", "ghr", "netretry-status", "github-switch-status"):
            self.assertFalse((self.bin_dir / name).exists() or (self.bin_dir / name).is_symlink())
        self.assertTrue((self.config_dir / "config.env").is_file())
        self.assertTrue((self.state_dir / "marker").is_file())

    def test_archive_install_checksum_verification_and_tamper_rejection(self):
        dist = self.base / "dist"
        dist.mkdir()
        archive, sums = _build_release_archive(dist, "v0.1.0")

        # Tampered checksums rejected without touching install_dir
        bad_sums = self.base / "BADSUMS.txt"
        bad_sums.write_text(f"{'0' * 64}  {archive.name}\n", encoding="utf-8")
        bad = self._run("install", "--from-archive", str(archive), "--checksums", str(bad_sums))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("SHA-256 mismatch", bad.stderr)
        self.assertFalse((self.install_dir / "current").exists())

        # Valid checksum succeeds (auto-detected sibling SHA256SUMS.txt too)
        ok = self._run("install", "--from-archive", str(archive))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.1.0")

        st = self._run("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("Current version: v0.1.0", st.stdout)
        self.assertIn(f"Config dir: {self.config_dir}", st.stdout)
        self.assertIn(f"State dir: {self.state_dir}", st.stdout)

        # Explicit checksums + --force + purge uninstall
        ok2 = self._run("install", "--from-archive", str(archive), "--checksums", str(sums), "--force")
        self.assertEqual(ok2.returncode, 0, ok2.stderr)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "config.env").write_text("MAX_TRIES=3\n", encoding="utf-8")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "state.txt").write_text("x\n", encoding="utf-8")
        purged = self._run("uninstall", "--purge-config", "--purge-state")
        self.assertEqual(purged.returncode, 0, purged.stderr)
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.state_dir.exists())

    def test_archive_rejects_path_traversal_and_symlinks(self):
        evil_trav = self.base / "evil-trav.tar.gz"
        with tarfile.open(evil_trav, "w:gz") as tf:
            info = tarfile.TarInfo("../escape.txt")
            data = b"pwn"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        r1 = self._run("install", "--from-archive", str(evil_trav), "--version", "v0.9.9")
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("Unsafe path", r1.stderr)

        evil_sym = self.base / "evil-sym.tar.gz"
        with tarfile.open(evil_sym, "w:gz") as tf:
            info = tarfile.TarInfo("netretry-v0.9.9/bin/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        r2 = self._run("install", "--from-archive", str(evil_sym), "--version", "v0.9.9")
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("disallowed link", r2.stderr)

    def test_upgrade_prune_keep_and_rollback(self):
        for ver in ("v0.1.0", "v0.2.0", "v0.3.0", "v0.4.0"):
            res = self._run("upgrade", "--from-local", str(ROOT), "--version", ver, "--keep", "2")
            self.assertEqual(res.returncode, 0, res.stderr)
            time.sleep(0.05)

        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.4.0")
        self.assertEqual(os.readlink(self.install_dir / "previous"), "releases/v0.3.0")
        releases = sorted(p.name for p in (self.install_dir / "releases").iterdir() if not p.name.startswith("."))
        self.assertEqual(releases, ["v0.3.0", "v0.4.0"])

        # Rollback without arg returns to previous
        rb = self._run("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.3.0")
        self.assertEqual(os.readlink(self.install_dir / "previous"), "releases/v0.4.0")

        # Rollback with explicit version switches back
        rb2 = self._run("rollback", "v0.4.0")
        self.assertEqual(rb2.returncode, 0, rb2.stderr)
        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.4.0")

    def test_failed_smoke_check_does_not_switch_current(self):
        # Install good version first
        r1 = self._run("install", "--from-local", str(ROOT), "--version", "v0.1.0")
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Build broken archive whose bin/netretry fails smoke test
        dist = self.base / "dist-broken"
        dist.mkdir()

        def break_netretry(pkg: Path) -> None:
            (pkg / "bin" / "netretry").write_text("#!/usr/bin/env bash\nexit 42\n", encoding="utf-8")

        archive, sums = _build_release_archive(dist, "v0.2.0", mutate_fn=break_netretry)
        r2 = self._run("upgrade", "--from-archive", str(archive), "--checksums", str(sums))
        self.assertNotEqual(r2.returncode, 0)
        # current must remain v0.1.0, and broken release dir must not exist
        self.assertEqual(os.readlink(self.install_dir / "current"), "releases/v0.1.0")
        self.assertFalse((self.install_dir / "releases" / "v0.2.0").exists())

    def test_refuses_to_overwrite_existing_pre_netretry_backup(self):
        self.bin_dir.mkdir(parents=True)
        (self.bin_dir / "git").write_text("first\n", encoding="utf-8")
        (self.bin_dir / "git").chmod(0o755)
        r1 = self._run("install", "--from-local", str(ROOT), "--version", "v0.1.0")
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # User replaces symlink with a brand new file while .pre-netretry already exists
        (self.bin_dir / "git").unlink()
        (self.bin_dir / "git").write_text("second\n", encoding="utf-8")
        (self.bin_dir / "git").chmod(0o755)

        r2 = self._run("install", "--from-local", str(ROOT), "--version", "v0.2.0")
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("existing backup", r2.stderr)
        self.assertEqual((self.bin_dir / "git.pre-netretry").read_text(encoding="utf-8"), "first\n")
        self.assertEqual((self.bin_dir / "git").read_text(encoding="utf-8"), "second\n")

    def test_uninstall_refuses_home_or_root_install_dir(self):
        marker = self.home / "keep-me"
        marker.write_text("safe\n", encoding="utf-8")
        for dangerous in (str(self.home), "/"):
            res = self._run("uninstall", env_extra={"NETRETRY_INSTALL_DIR": dangerous})
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unsafe install directory", res.stderr)
        self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
