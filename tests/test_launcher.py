import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path


def find_launcher_binary() -> Path | None:
    env_bin = os.environ.get("PROMPTDECK_LAUNCHER_BIN")
    if env_bin:
        return Path(env_bin)
    default = Path(__file__).resolve().parent.parent / "launcher" / "build" / "promptdeck-launcher"
    if default.is_file():
        return default
    return None


LAUNCHER = find_launcher_binary()


def write_stub_cli(directory: Path, output_file: Path, name: str = "promptdeck") -> Path:
    script = directory / name
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{output_file}"\n'
        "exit 42\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@unittest.skipUnless(
    sys.platform.startswith("linux") and LAUNCHER is not None,
    "native Linux launcher binary not built",
)
class LauncherTests(unittest.TestCase):
    def run_launcher(self, args=(), env_overrides=None):
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [str(LAUNCHER), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_sends_show_request_to_running_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "promptdeck.sock"
            received = []
            ready = threading.Event()
            done = threading.Event()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(sock_path))
                server.listen(4)
                server.settimeout(0.5)

                def serve():
                    ready.set()
                    try:
                        conn, _ = server.accept()
                    except OSError:
                        return
                    with conn:
                        received.append(conn.recv(64))
                    done.set()

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                ready.wait(timeout=2)

                result = self.run_launcher(
                    env_overrides={
                        "XDG_RUNTIME_DIR": tmp,
                        "PROMPTDECK_CLI": str(Path(tmp) / "must-not-run"),
                    }
                )
                done.wait(timeout=2)
                thread.join(timeout=2)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(received, [b"show\n"])

    def test_falls_back_when_socket_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "args.txt"
            stub = write_stub_cli(root, marker)

            result = self.run_launcher(
                env_overrides={"XDG_RUNTIME_DIR": tmp, "PROMPTDECK_CLI": str(stub)}
            )

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    def test_falls_back_when_socket_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_path = root / "promptdeck.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(sock_path))

            marker = root / "args.txt"
            stub = write_stub_cli(root, marker)

            result = self.run_launcher(
                env_overrides={"XDG_RUNTIME_DIR": tmp, "PROMPTDECK_CLI": str(stub)}
            )

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    def test_forwards_arguments_without_connecting_to_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_path = root / "promptdeck.sock"
            received = []
            stop = threading.Event()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(sock_path))
                server.listen(4)
                server.settimeout(0.05)

                def serve():
                    while not stop.is_set():
                        try:
                            conn, _ = server.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            received.append(conn.recv(64))

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                marker = root / "args.txt"
                stub = write_stub_cli(root, marker)

                result = self.run_launcher(
                    args=("--config", "/tmp/custom.toml"),
                    env_overrides={"XDG_RUNTIME_DIR": tmp, "PROMPTDECK_CLI": str(stub)},
                )
                stop.set()
                thread.join(timeout=2)

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertEqual(received, [])
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["--config", "/tmp/custom.toml"])

    def test_falls_back_when_peer_closes_immediately_without_sigpipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_path = root / "promptdeck.sock"
            accepted = threading.Event()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(sock_path))
                server.listen(4)
                server.settimeout(0.5)

                def serve():
                    try:
                        conn, _ = server.accept()
                    except OSError:
                        return
                    conn.close()
                    accepted.set()

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                marker = root / "args.txt"
                stub = write_stub_cli(root, marker)

                result = self.run_launcher(
                    env_overrides={"XDG_RUNTIME_DIR": tmp, "PROMPTDECK_CLI": str(stub)}
                )
                accepted.wait(timeout=2)
                thread.join(timeout=2)

            self.assertIn(result.returncode, (0, 42), result.stderr)

    def test_falls_back_when_socket_path_exceeds_sun_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep = root / ("a" * 120)
            deep.mkdir()
            marker = root / "args.txt"
            stub = write_stub_cli(root, marker)

            result = self.run_launcher(
                env_overrides={"XDG_RUNTIME_DIR": str(deep), "PROMPTDECK_CLI": str(stub)}
            )

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    def test_refuses_to_exec_itself_via_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_launcher(
                env_overrides={"XDG_RUNTIME_DIR": tmp, "PROMPTDECK_CLI": str(LAUNCHER)}
            )

            self.assertEqual(result.returncode, 127)
            self.assertIn("PROMPTDECK_CLI", result.stderr)

    def test_skips_itself_when_searching_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self_dir = root / "self"
            real_dir = root / "real"
            self_dir.mkdir()
            real_dir.mkdir()
            (self_dir / "promptdeck").symlink_to(LAUNCHER)
            marker = root / "args.txt"
            write_stub_cli(real_dir, marker)

            env = os.environ.copy()
            env.pop("PROMPTDECK_CLI", None)
            env["XDG_RUNTIME_DIR"] = tmp
            env["PATH"] = f"{self_dir}:{real_dir}"

            result = subprocess.run(
                [str(self_dir / "promptdeck")],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    @unittest.skipIf(
        Path(f"/run/user/{os.geteuid()}/promptdeck.sock").exists(),
        "live daemon socket exists at default runtime path",
    )
    def test_empty_xdg_runtime_dir_does_not_use_cwd_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decoy_sock = root / "promptdeck.sock"
            received = []
            stop = threading.Event()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(decoy_sock))
                server.listen(4)
                server.settimeout(0.05)

                def serve():
                    while not stop.is_set():
                        try:
                            conn, _ = server.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            received.append(conn.recv(64))

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                marker = root / "args.txt"
                stub = write_stub_cli(root, marker)

                env = os.environ.copy()
                env["XDG_RUNTIME_DIR"] = ""
                env["PROMPTDECK_CLI"] = str(stub)
                result = subprocess.run(
                    [str(LAUNCHER)],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                stop.set()
                thread.join(timeout=2)

            self.assertEqual(received, [])
            self.assertIn(result.returncode, (0, 42), result.stderr)


if __name__ == "__main__":
    unittest.main()
