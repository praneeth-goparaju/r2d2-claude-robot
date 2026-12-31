"""No test may use the internet or make a sound. A slow or changed service would fail a
test that has nothing to do with it, and the songs would play on whatever computer runs
the tests, also at night."""
import os.path
import socket
import subprocess


class UsedTheInternet(BaseException):
    """Not an ordinary Exception: the robot's own code catches every one of those, and the
    test would pass without anybody noticing."""


_HERE = ("127.0.0.1", "::1", "localhost", None, "")
_connect, _lookup = socket.socket.connect, socket.getaddrinfo


def _only_connect_here(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in _HERE:
        raise UsedTheInternet(f"a test tried to reach {address}: patch that call")
    return _connect(self, address)


def _only_look_up_here(host, *args, **kwargs):
    if host not in _HERE:
        raise UsedTheInternet(f"a test tried to look up {host}: patch that call")
    return _lookup(host, *args, **kwargs)


socket.socket.connect, socket.getaddrinfo = _only_connect_here, _only_look_up_here

PLAYERS = {"afplay", "aplay", "mpg123", "say", "espeak", "espeak-ng"}


class _SilentPopen(subprocess.Popen):
    """subprocess.run uses this too, so every player ends at once without a sound."""

    def __init__(self, args, *rest, **kwargs):
        if not isinstance(args, str) and os.path.basename(str(args[0])) in PLAYERS:
            args = ["true"]
        super().__init__(args, *rest, **kwargs)


subprocess.Popen = _SilentPopen
