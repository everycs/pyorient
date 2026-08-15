# -*- coding: utf-8 -*-
"""
Tests for OrientSocket dead file descriptor detection and recovery.

GT-17599: PyOrient connection pool returns dead FDs (-1) causing
impacts job failures on lenovo-prod.

These are unit tests using unittest.mock -- no live OrientDB required.
"""

import socket
import unittest
from unittest.mock import patch, MagicMock

from pyorient.orient import OrientSocket
from pyorient.exceptions import PyOrientConnectionException


def _make_connected_socket(host="localhost", port=2424):
    """Create an OrientSocket and fake it into connected state."""
    with patch.object(socket, "socket") as mock_sock_cls:
        mock_sock = MagicMock()
        mock_sock.fileno.return_value = 5  # valid FD
        mock_sock_cls.return_value = mock_sock

        orient_sock = OrientSocket(host, port)

    # Simulate a successful connect
    orient_sock._socket = mock_sock
    orient_sock.connected = True
    orient_sock.protocol = 36
    return orient_sock


def _patch_reconnect(orient_sock, new_fd=7):
    """Return context manager that patches both _reset_socket and connect
    to simulate a clean reconnection without creating real sockets."""
    reset_patch = patch.object(orient_sock, "_reset_socket")
    connect_patch = patch.object(orient_sock, "connect")

    class _Ctx:
        def __enter__(self):
            self.mock_reset = reset_patch.__enter__()
            self.mock_connect = connect_patch.__enter__()

            def fake_connect():
                new_sock = MagicMock()
                new_sock.fileno.return_value = new_fd
                orient_sock._socket = new_sock
                orient_sock.connected = True

            self.mock_connect.side_effect = fake_connect
            return self

        def __exit__(self, *args):
            connect_patch.__exit__(*args)
            reset_patch.__exit__(*args)

    return _Ctx()


class TestReadSetsConnectedFalse(unittest.TestCase):
    """read() must set self.connected = False when it closes the socket.

    Bug: lines 169 and 180 in orient.py close the socket but never
    set self.connected = False, leaving the flag stale.
    """

    def test_read_zero_bytes_sets_connected_false(self):
        """When server disconnects (recv returns 0 bytes), connected
        must be False after the exception."""
        orient_sock = _make_connected_socket()
        mock_sock = orient_sock._socket

        # select says socket is ready to read
        with patch("pyorient.orient.select") as mock_select:
            mock_select.select.return_value = ([mock_sock], [], [])
            # recv_into returns 0 -> server went down
            mock_sock.recv_into.return_value = 0

            with self.assertRaises(PyOrientConnectionException):
                orient_sock.read(10)

        self.assertFalse(
            orient_sock.connected,
            "connected flag must be False after read() closes socket due to zero bytes received",
        )

    def test_read_socket_in_error_sets_connected_false(self):
        """When select reports socket in error state, connected must
        be False after the exception."""
        orient_sock = _make_connected_socket()
        mock_sock = orient_sock._socket

        with patch("pyorient.orient.select") as mock_select:
            # select reports error on socket
            mock_select.select.return_value = ([], [], [mock_sock])

            with self.assertRaises(PyOrientConnectionException):
                orient_sock.read(10)

        self.assertFalse(
            orient_sock.connected,
            "connected flag must be False after read() closes socket due to socket error",
        )


class TestGetConnectionDeadFD(unittest.TestCase):
    """get_connection() must not return a socket with FD == -1.

    When a socket has been closed at the OS level, fileno() returns -1.
    The current code only checks self.connected (a boolean flag) and
    will happily return a dead socket.
    """

    def test_get_connection_rejects_negative_fd(self):
        """get_connection() must not return a socket whose fileno() is -1."""
        orient_sock = _make_connected_socket()
        mock_sock = orient_sock._socket

        # Simulate OS-level socket closure: fileno returns -1
        mock_sock.fileno.return_value = -1

        # get_connection should detect the dead FD and reconnect.
        with _patch_reconnect(orient_sock, new_fd=6):
            result = orient_sock.get_connection()

        self.assertNotEqual(result.fileno(), -1, "get_connection() returned a socket with FD == -1")

    def test_get_connection_reconnects_on_dead_fd(self):
        """When FD is -1 and host/port are available, get_connection()
        should create a fresh socket and reconnect."""
        orient_sock = _make_connected_socket()
        old_mock = orient_sock._socket

        # Simulate dead FD
        old_mock.fileno.return_value = -1

        with _patch_reconnect(orient_sock, new_fd=7) as ctx:
            result = orient_sock.get_connection()

        ctx.mock_connect.assert_called_once()
        self.assertNotEqual(result.fileno(), -1, "After reconnect, socket FD should be valid")
        self.assertIsNot(
            result,
            old_mock,
            "get_connection() should return a new socket, not the dead one",
        )


class TestGetConnectionStaleFlagIntegration(unittest.TestCase):
    """Integration scenario: read() closes socket but flag is stale,
    then get_connection() is called again.

    This simulates the exact production failure: a query fails because
    the server disconnected, read() closes the socket but does not set
    connected=False, then the next query calls get_connection() which
    returns the dead socket.
    """

    def test_read_failure_then_get_connection(self):
        """After read() fails with zero bytes, the next
        get_connection() must not return the dead socket."""
        orient_sock = _make_connected_socket()
        mock_sock = orient_sock._socket

        # Step 1: read() encounters server disconnection
        with patch("pyorient.orient.select") as mock_select:
            mock_select.select.return_value = ([mock_sock], [], [])
            mock_sock.recv_into.return_value = 0

            with self.assertRaises(PyOrientConnectionException):
                orient_sock.read(10)

        # Step 2: mock_sock is now "closed" -- fileno returns -1
        mock_sock.fileno.return_value = -1

        # Step 3: next call to get_connection() should detect the problem
        with _patch_reconnect(orient_sock, new_fd=8):
            result = orient_sock.get_connection()

        self.assertNotEqual(
            result.fileno(),
            -1,
            "get_connection() should have reconnected after read() failure",
        )


if __name__ == "__main__":
    unittest.main()
