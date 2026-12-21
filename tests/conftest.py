"""Application-level outbound network tripwires for the test suite."""
from __future__ import annotations

import os
import socket
import subprocess

import pytest


@pytest.fixture(autouse=True)
def block_unmocked_network_and_gws(monkeypatch):
    """Fail tests that attempt a real socket connection or invoke GWS."""
    def blocked(*args, **kwargs):
        raise AssertionError("Unmocked outbound network access is disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket.socket, "sendto", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)

    real_run = subprocess.run
    real_popen = subprocess.Popen

    def executable_name(command):
        if isinstance(command, (list, tuple)) and command:
            tokens=[os.fspath(item) for item in command if isinstance(item,(str,bytes,os.PathLike))]
            return "gws" if any(os.path.basename(os.fsdecode(item)).casefold()=="gws" for item in tokens) else ""
        if isinstance(command, (str, bytes, os.PathLike)):
            tokens=os.fsdecode(command).split()
            return "gws" if any(os.path.basename(item).casefold()=="gws" for item in tokens) else ""
        return ""

    def guarded_run(command, *args, **kwargs):
        if executable_name(command) == "gws":
            raise AssertionError("GWS subprocess invocation is disabled in tests")
        return real_run(command, *args, **kwargs)

    def guarded_popen(command, *args, **kwargs):
        if executable_name(command) == "gws":
            raise AssertionError("GWS subprocess invocation is disabled in tests")
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
