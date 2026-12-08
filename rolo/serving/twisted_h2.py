"""
The HTTP/2 connection rolo serves with: twisted's ``H2Connection``, with fixes. Requires twisted with HTTP/2 support
(``twisted[http2]``).
"""

import h2.connection
from twisted.web._http2 import H2Connection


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
