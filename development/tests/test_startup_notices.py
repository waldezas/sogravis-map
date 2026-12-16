"""Isolated checks for startup notices; no server socket or user data is used."""
import io
import os
import unittest
from unittest import mock

from app.backend import server


class StartupNoticesTest(unittest.TestCase):
    def test_redirected_notice_is_plain_and_precedes_browser(self):
        output = io.StringIO()
        cfg = mock.Mock(port=8765)
        cfg.exit.is_set.return_value = True
        srv = mock.Mock()

        def browser(_api):
            print("BROWSER")

        with mock.patch.object(server, "build_server", return_value=(srv, cfg)), \
             mock.patch.object(server.threading, "Thread"), \
             mock.patch("sys.stdout", output):
            server.run(port=8765, on_ready=browser)
        lines = output.getvalue().splitlines()
        address = next(i for i, line in enumerate(lines) if line.startswith("Server on "))
        self.assertEqual(lines[address + 1:address + 3], [
            "Enjoying Sogravis Map? Consider supporting — thank you!",
            "BROWSER",
        ])
        self.assertNotIn("\x1b", output.getvalue())
        srv.server_close.assert_called_once()

    def test_terminal_notice_is_yellow_on_posix(self):
        output = io.StringIO()
        with mock.patch.object(output, "isatty", return_value=True), \
             mock.patch.object(server.os, "name", "posix"), \
             mock.patch("sys.stdout", output):
            server._print_support_notice()
        self.assertTrue(output.getvalue().startswith("\x1b[33m"))
        self.assertTrue(output.getvalue().endswith("\x1b[0m\n"))

    @unittest.skipUnless(os.name == "nt", "Windows console API")
    def test_windows_notice_keeps_existing_background_and_restores_attributes(self):
        import ctypes
        import msvcrt

        output = io.StringIO()
        kernel = mock.Mock()

        def get_attributes(_handle, info):
            info._obj.attributes = 0x27
            return True

        kernel.GetConsoleScreenBufferInfo.side_effect = get_attributes
        with mock.patch.object(output, "isatty", return_value=True), \
             mock.patch.object(output, "fileno", return_value=1), \
             mock.patch.object(msvcrt, "get_osfhandle", return_value=123), \
             mock.patch.object(ctypes, "windll", kernel32=kernel), \
             mock.patch("sys.stdout", output):
            server._print_support_notice()
        self.assertEqual(kernel.SetConsoleTextAttribute.call_args_list,
                         [mock.call(123, 0x2E), mock.call(123, 0x27)])
        self.assertNotIn("\x1b", output.getvalue())


if __name__ == "__main__":
    unittest.main()
