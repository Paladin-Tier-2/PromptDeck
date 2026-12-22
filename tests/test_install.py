import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install" / "install.sh"


def find_system_python() -> str | None:
    python = shutil.which("python3")
    if not python:
        return None
    check = subprocess.run(
        [python, "-c", "import pip, setuptools, wheel, venv"],
        capture_output=True,
        check=False,
    )
    return python if check.returncode == 0 else None


SYSTEM_PYTHON = find_system_python()


@unittest.skipUnless(
    sys.platform.startswith("linux") and SYSTEM_PYTHON is not None,
    "requires Linux and python3 with pip, setuptools, wheel, and venv",
)
class InstallScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wheel_dir = tempfile.TemporaryDirectory()
        build = subprocess.run(
            [
                SYSTEM_PYTHON,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "-w",
                cls.wheel_dir.name,
                str(REPO_ROOT),
            ],
            env={**os.environ, "PIP_REQUIRE_VIRTUALENV": "0"},
            capture_output=True,
            text=True,
            check=False,
        )
        if build.returncode != 0:
            cls.wheel_dir.cleanup()
            raise RuntimeError(f"failed to build test wheel: {build.stderr}")
        wheels = list(Path(cls.wheel_dir.name).glob("promptdeck_qt-*.whl"))
        if len(wheels) != 1:
            cls.wheel_dir.cleanup()
            raise RuntimeError(f"expected 1 wheel, found {wheels}")
        cls.wheel = wheels[0]

    @classmethod
    def tearDownClass(cls):
        cls.wheel_dir.cleanup()

    def make_minimal_path(self, directory: Path, extra_bins: dict[str, str] | None = None) -> str:
        bin_dir = directory / "path"
        bin_dir.mkdir()
        for tool in ("sh", "python3", "mkdir", "ln", "rm", "mktemp", "mv", "chmod", "printf"):
            target = shutil.which(tool)
            if target:
                (bin_dir / tool).symlink_to(target)
        if extra_bins:
            for name, content in extra_bins.items():
                script = bin_dir / name
                script.write_text(content, encoding="utf-8")
                script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return str(bin_dir)

    def run_install(self, root: Path, data_dir: Path | None = None, path_override: str | None = None):
        data = data_dir or (root / "data")
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.update(
            {
                "PROMPTDECK_PACKAGE": str(self.wheel),
                "PIP_NO_DEPS": "1",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_DATA_HOME": str(data),
                "XDG_BIN_HOME": str(root / "bin"),
            }
        )
        if path_override is not None:
            env["PATH"] = path_override
        return subprocess.run(
            ["sh", str(INSTALL_SH), "--yes", "--no-service"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def assert_launcher_fast_path(self, binary: Path, root: Path):
        sock_dir = root / "run"
        sock_dir.mkdir(exist_ok=True)
        received = []
        done = threading.Event()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(sock_dir / "promptdeck.sock"))
            server.listen(2)
            server.settimeout(0.5)

            def serve():
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    received.append(conn.recv(64))
                done.set()

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            result = subprocess.run(
                [str(binary)],
                env={**os.environ, "XDG_RUNTIME_DIR": str(sock_dir)},
                capture_output=True,
                text=True,
                timeout=5,
            )
            done.wait(timeout=2)
            thread.join(timeout=2)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(received, [b"show\n"])

    def test_wheel_includes_launcher_source(self):
        with zipfile.ZipFile(self.wheel) as archive:
            self.assertIn("promptdeck/launcher.cpp", archive.namelist())

    def test_fresh_install_builds_native_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_install(root)
            self.assertEqual(result.returncode, 0, result.stderr)

            launcher = root / "bin" / "promptdeck"
            venv_cli = root / "data" / "promptdeck" / "venv" / "bin" / "promptdeck"
            self.assertTrue(launcher.is_file())
            self.assertFalse(launcher.is_symlink())
            self.assertTrue(venv_cli.read_bytes().startswith(b"#!"))
            self.assert_launcher_fast_path(launcher, root)
            self.assertEqual(
                [p.name for p in (root / "bin").iterdir()],
                ["promptdeck"],
            )

            help_result = subprocess.run(
                [str(launcher), "--help"], capture_output=True, text=True, timeout=5
            )
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("promptdeck", help_result.stdout.lower())

    def test_upgrade_from_symlink_replaces_atomically_without_corrupting_venv_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_cc_path = self.make_minimal_path(root)
            first = self.run_install(root, path_override=no_cc_path)
            self.assertEqual(first.returncode, 0, first.stderr)
            launcher = root / "bin" / "promptdeck"
            venv_cli = root / "data" / "promptdeck" / "venv" / "bin" / "promptdeck"
            self.assertTrue(launcher.is_symlink())
            original_cli = venv_cli.read_bytes()

            second = self.run_install(root)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertFalse(launcher.is_symlink())
            self.assertTrue(launcher.read_bytes().startswith(b"\x7fELF"))
            self.assertEqual(venv_cli.read_bytes(), original_cli)
            self.assert_launcher_fast_path(launcher, root)

    def test_falls_back_to_python_symlink_without_compiler(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_cc_path = self.make_minimal_path(root)
            result = self.run_install(root, path_override=no_cc_path)
            self.assertEqual(result.returncode, 0, result.stderr)

            launcher = root / "bin" / "promptdeck"
            venv_cli = root / "data" / "promptdeck" / "venv" / "bin" / "promptdeck"
            self.assertTrue(launcher.is_symlink())
            self.assertEqual(launcher.resolve(), venv_cli.resolve())

    def test_upgrade_from_binary_falls_back_to_symlink_when_compiler_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self.run_install(root)
            self.assertEqual(first.returncode, 0, first.stderr)
            launcher = root / "bin" / "promptdeck"
            venv_cli = root / "data" / "promptdeck" / "venv" / "bin" / "promptdeck"
            self.assertFalse(launcher.is_symlink())

            no_cc_path = self.make_minimal_path(root)
            second = self.run_install(root, path_override=no_cc_path)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertTrue(launcher.is_symlink())
            self.assertEqual(launcher.resolve(), venv_cli.resolve())

    def test_falls_back_to_symlink_when_compile_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            failing_cc_path = self.make_minimal_path(
                root,
                extra_bins={"c++": "#!/bin/sh\nexit 1\n"},
            )
            result = self.run_install(root, path_override=failing_cc_path)
            self.assertEqual(result.returncode, 0, result.stderr)

            launcher = root / "bin" / "promptdeck"
            venv_cli = root / "data" / "promptdeck" / "venv" / "bin" / "promptdeck"
            self.assertTrue(launcher.is_symlink())
            self.assertEqual(launcher.resolve(), venv_cli.resolve())
            self.assertEqual([p.name for p in (root / "bin").iterdir()], ["promptdeck"])

    def test_fresh_install_handles_spaces_in_data_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spaced_data = root / "my data dir"
            result = self.run_install(root, data_dir=spaced_data)
            self.assertEqual(result.returncode, 0, result.stderr)

            launcher = root / "bin" / "promptdeck"
            self.assertFalse(launcher.is_symlink())
            help_result = subprocess.run(
                [str(launcher), "--help"], capture_output=True, text=True, timeout=5
            )
            self.assertEqual(help_result.returncode, 0, help_result.stderr)


if __name__ == "__main__":
    unittest.main()
