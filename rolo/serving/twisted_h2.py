"""
The HTTP/2 connection rolo serves with: twisted's ``H2Connection``, with fixes. Requires twisted with HTTP/2 support
(``twisted[http2]``).
"""

import h2.connection
import h2.settings
from twisted.web._http2 import H2Connection

DEFAULT_WINDOW_SIZE = 65535
"""HTTP/2's initial flow-control window of a stream and of a connection, in bytes. A connection's window starts at this
size whatever the SETTINGS say, so a window can't start smaller."""

MAX_WINDOW_SIZE = 2**31 - 1
"""The largest flow-control window HTTP/2 allows, in bytes."""


def check_window_size(name: str, size: int):
    """
    Raises a ``ValueError`` if ``size`` is not a flow-control window rolo can advertise.

    :param name: the name of the setting, for the error message
    :param size: the size of the window in bytes
    """
    if not DEFAULT_WINDOW_SIZE <= size <= MAX_WINDOW_SIZE:
        raise ValueError(
            f"{name} must be between {DEFAULT_WINDOW_SIZE} and {MAX_WINDOW_SIZE} bytes, got {size}"
        )


def advertise_stream_window(conn: h2.connection.H2Connection, size: int):
    """
    Makes the connection advertise ``size`` as ``SETTINGS_INITIAL_WINDOW_SIZE`` in the SETTINGS frame that starts it,
    as the receive window of every stream. h2 applies a changed setting only once the peer acknowledged it, which
    would leave the streams opened until then with the default window in h2's view, but not in the peer's. A value
    in the first SETTINGS frame applies right away instead: the peer sends no more than the default window allows
    until it received the frame, which is within ``size``.

    Call it before ``initiate_connection``. The connection's own receive window isn't affected: it starts at 65,535
    bytes, which h2 took from the settings when it set up the connection, see ``open_connection_window``.

    :param conn: the h2 connection, not initiated yet
    :param size: the receive window of every stream in bytes
    """
    values = dict(conn.local_settings.items())
    values[h2.settings.SettingCodes.INITIAL_WINDOW_SIZE] = size
    conn.local_settings = h2.settings.Settings(
        client=conn.config.client_side, initial_values=values
    )


def open_connection_window(conn: h2.connection.H2Connection, size: int):
    """
    Opens the connection's receive window from HTTP/2's default 65,535 bytes to ``size``, with a WINDOW_UPDATE frame,
    since SETTINGS can't change it. Call it after ``initiate_connection``, whose SETTINGS frame has to come first.

    :param conn: the h2 connection, just initiated
    :param size: the receive window of the connection in bytes
    """
    if size > DEFAULT_WINDOW_SIZE:
        conn.increment_flow_control_window(size - DEFAULT_WINDOW_SIZE)


class ClampedWindowH2Connection(h2.connection.H2Connection):
    """
    The ``h2`` connection state machine of a ``RoloH2Connection``, which reports a negative flow-control window as 0.

    A client that lowers its ``SETTINGS_INITIAL_WINDOW_SIZE`` makes the windows of open streams smaller, negative if
    more was sent than the new size allows. twisted's sending loop (``H2Connection._sendPrioritisedData``) sizes the
    next DATA frame by the window, and a negative size slices the queued data from its end, so the loop tried to send
    more than the window allows. h2 raised a ``FlowControlError``, which nothing caught, and the loop stopped for good:
    no data was sent anymore on any stream of the connection. With 0, the loop sends nothing until the client opens
    the window again. h2 itself only compares the window with the size of the data to send, where 0 forbids sending
    just like a negative window.
    """

    def local_flow_control_window(self, stream_id: int) -> int:
        return max(0, super().local_flow_control_window(stream_id))


class RoloH2Connection(H2Connection):
    """
    twisted's ``H2Connection``, with a ``ClampedWindowH2Connection`` as its ``h2`` connection state machine.
    """

    def __init__(self, reactor=None):
        super().__init__(reactor)
        # nothing was sent yet: ``connectionMade`` initiates the connection
        self.conn = ClampedWindowH2Connection(self.conn.config)
