"""Suite-wide test safeguards.

* Tests may never open a network connection to a non-local host, so an
  unmocked call to ESPN, the NBA API or the database fails loudly instead of
  reaching a live service or production data.
* The NBA API cooldown is module state, so it is reset around every test.
"""
import socket

import pytest

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def block_non_local_connections(monkeypatch):
    real_connect = socket.socket.connect

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if str(host) not in LOOPBACK:
            raise ConnectionRefusedError(
                f"Tests may not open a network connection to {host}"
            )
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture(autouse=True)
def reset_nba_api_cooldown():
    import nba_predictions

    nba_predictions.reset_nba_api_cooldown()
    yield
    nba_predictions.reset_nba_api_cooldown()
