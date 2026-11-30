from __future__ import annotations

import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

from immich_sync_helper.gui.single_instance import instance_name

HAS_QT = importlib.util.find_spec("PySide6") is not None


class InstanceNameTests(unittest.TestCase):
    def test_same_config_same_name(self) -> None:
        self.assertEqual(instance_name(Path("/tmp/a/config.toml")), instance_name(Path("/tmp/a/../a/config.toml")))

    def test_different_configs_differ(self) -> None:
        self.assertNotEqual(instance_name(Path("/tmp/a.toml")), instance_name(Path("/tmp/b.toml")))

    def test_name_is_short_enough_for_a_unix_socket(self) -> None:
        self.assertLessEqual(len(instance_name(Path("/" + "x" * 300))), 24)


@unittest.skipUnless(HAS_QT, "PySide6 not installed")
class ActivationRoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QCoreApplication

        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def _pump(self, until, timeout: float = 3.0) -> None:  # noqa: ANN001
        from PySide6.QtCore import QCoreApplication

        deadline = time.monotonic() + timeout
        while not until() and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.01)

    def test_second_open_activates_the_first(self) -> None:
        import subprocess
        import sys

        from immich_sync_helper.gui.single_instance import ActivationServer, request_activation

        def ask(config: Path) -> subprocess.Popen:
            # A separate process, like the tray or a second launch.
            code = (
                "import sys; from pathlib import Path; "
                "from PySide6.QtCore import QCoreApplication; app = QCoreApplication([]); "
                "from immich_sync_helper.gui.single_instance import request_activation; "
                "print(request_activation(Path(sys.argv[1]), timeout_ms=2000))"
            )
            return subprocess.Popen(
                [sys.executable, "-c", code, str(config)],
                stdout=subprocess.PIPE,
                text=True,
                env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            )

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            self.assertFalse(request_activation(config, timeout_ms=200))

            activated: list[bool] = []
            server = ActivationServer(config, lambda: activated.append(True))
            try:
                self.assertTrue(server.listening)
                client = ask(config)
                self._pump(lambda: activated and client.poll() is not None, timeout=15)
                self.assertEqual(client.communicate()[0].strip(), "True")
                self.assertEqual(activated, [True])

                other = ask(Path(directory) / "other.toml")
                self._pump(lambda: other.poll() is not None, timeout=15)
                self.assertEqual(other.communicate()[0].strip(), "False")
                self.assertEqual(activated, [True])
            finally:
                server.close()
            self.assertFalse(request_activation(config, timeout_ms=200))

class PidParsingTests(unittest.TestCase):
    def test_parse_pid(self) -> None:
        from immich_sync_helper.gui.single_instance import _parse_pid

        self.assertEqual(_parse_pid(b"1234\n"), 1234)
        self.assertIsNone(_parse_pid(b""))
        self.assertIsNone(_parse_pid(b"garbage"))
