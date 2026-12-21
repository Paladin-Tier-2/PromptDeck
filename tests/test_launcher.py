import errno
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

LAUNCHER_SRC = Path(__file__).resolve().parent.parent / "src" / "promptdeck" / "launcher.cpp"


def find_cxx() -> str | None:
    for compiler in ("c++", "g++", "clang++"):
        path = shutil.which(compiler)
        if path:
            return path
    return None


CXX = find_cxx()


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


def compile_launcher(
    compiler: str,
    output: Path,
    default_cli: Path | None,
    extra_flags: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    command = [
        compiler,
        "-std=c++17",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Wpedantic",
        "-Wconversion",
        "-Wshadow",
        "-Werror",
        *extra_flags,
    ]
    if default_cli is not None:
        command.append(f'-DPROMPTDECK_DEFAULT_CLI="{default_cli}"')
    command.extend([str(LAUNCHER_SRC), "-o", str(output)])
    return subprocess.run(command, capture_output=True, text=True, check=False)


@unittest.skipUnless(
    sys.platform.startswith("linux") and CXX is not None,
    "requires Linux and a C++17 compiler",
)
class LauncherTests(unittest.TestCase):
    def build_with_stub(self, root: Path):
        marker = root / "args.txt"
        stub = write_stub_cli(root, marker)
        binary = root / "promptdeck-launcher"
        result = compile_launcher(CXX, binary, stub)
        self.assertEqual(result.returncode, 0, result.stderr)
        return binary, marker

    def run_launcher(self, binary: Path, args=(), env_overrides=None, cwd=None):
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [str(binary), *args],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_compile_requires_default_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = compile_launcher(CXX, Path(tmp) / "launcher", None)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("PROMPTDECK_DEFAULT_CLI", result.stderr)

    def test_sends_show_request_to_running_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
            sock_path = root / "promptdeck.sock"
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

                result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": tmp})
                done.wait(timeout=2)
                thread.join(timeout=2)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(received, [b"show\n"])
        self.assertFalse(marker.exists())

    def test_falls_back_when_socket_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)

            result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": tmp})

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    def test_falls_back_when_socket_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(root / "promptdeck.sock"))

            result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": tmp})

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    def test_falls_back_on_saturated_accept_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
            sock_path = root / "promptdeck.sock"
            fillers = []

            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                    server.bind(str(sock_path))
                    server.listen(1)

                    saturated_errno = None
                    for _ in range(32):
                        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        client.setblocking(False)
                        try:
                            client.connect(str(sock_path))
                        except OSError as exc:
                            saturated_errno = exc.errno
                            client.close()
                            break
                        fillers.append(client)

                    self.assertEqual(saturated_errno, errno.EAGAIN)

                    start = time.perf_counter()
                    result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": tmp})
                    elapsed = time.perf_counter() - start
            finally:
                for client in fillers:
                    client.close()

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())
            self.assertLess(elapsed, 0.2)

    def test_forwards_arguments_without_connecting_to_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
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
                result = self.run_launcher(
                    binary,
                    args=("--config", "/tmp/custom.toml"),
                    env_overrides={"XDG_RUNTIME_DIR": tmp},
                )
                stop.set()
                thread.join(timeout=2)

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertEqual(received, [])
            self.assertEqual(
                marker.read_text(encoding="utf-8").splitlines(),
                ["--config", "/tmp/custom.toml"],
            )

    def test_falls_back_when_peer_closes_immediately_without_sigpipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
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
                result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": tmp})
                accepted.wait(timeout=2)
                thread.join(timeout=2)

            self.assertIn(result.returncode, (0, 42), result.stderr)

    def test_falls_back_when_socket_path_exceeds_sun_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, marker = self.build_with_stub(root)
            deep = root / ("a" * 120)
            deep.mkdir()

            result = self.run_launcher(binary, env_overrides={"XDG_RUNTIME_DIR": str(deep)})

            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertTrue(marker.exists())

    @unittest.skipIf(
        Path(f"/run/user/{os.geteuid()}/promptdeck.sock").exists(),
        "live daemon socket exists at default runtime path",
    )
    def test_empty_xdg_runtime_dir_does_not_use_cwd_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary, _ = self.build_with_stub(root)
            received = []
            stop = threading.Event()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(root / "promptdeck.sock"))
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
                result = self.run_launcher(
                    binary,
                    env_overrides={"XDG_RUNTIME_DIR": ""},
                    cwd=tmp,
                )
                stop.set()
                thread.join(timeout=2)

            self.assertEqual(received, [])
            self.assertIn(result.returncode, (0, 42), result.stderr)


if __name__ == "__main__":
    unittest.main()
