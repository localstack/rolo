"""
The HTTP/2 connection rolo serves with: twisted's ``H2Connection``, with fixes, and the flow control of the HTTP/2
connections that carry gRPC calls. Requires twisted with HTTP/2 support (``twisted[http2]``).
"""

import typing as t

import h2.connection
import h2.events
import h2.exceptions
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


def open_connection_window(conn: h2.connection.H2Connection, size: int):
    """
    Opens the connection's receive window from HTTP/2's default 65,535 bytes to ``size``, with a WINDOW_UPDATE frame,
    since SETTINGS can't change it. Call it after ``initiate_connection``, whose SETTINGS frame has to come first.

    :param conn: the h2 connection, just initiated
    :param size: the receive window of the connection in bytes
    """
    if size > DEFAULT_WINDOW_SIZE:
        conn.increment_flow_control_window(size - DEFAULT_WINDOW_SIZE)


BDP_PING_DATA = b"rolo-bdp"
"""The opaque data of the PINGs that measure a connection's bandwidth-delay product, see ``BdpEstimator``."""

MIN_DATA_BEFORE_PING = 16 * 1024
"""The bytes that have to arrive since the last measurement before ``BdpEstimator`` sends the next PING: one DATA
frame of the default size."""


class BdpEstimator:
    """
    Estimates the bandwidth-delay product (BDP) of an HTTP/2 connection from the data it receives, like grpc-go does:
    when data arrives while no measurement runs, it sends a PING, and counts the bytes that arrive until the PING's
    ACK, about one round trip later. A sample that comes close to the estimate means the peer may have sent as much
    as the windows allowed, so the estimate grows to twice the sample, up to ``limit``.

    Unlike grpc-go and gRPC C-core, a sample doesn't also need to show more bandwidth than the samples before, which
    they use to keep data queued on the way from growing the estimate. Within one host, like from a Docker container,
    the reactor thread is what limits the bandwidth, and the data queued in front of it what the round trip consists
    of: the bandwidth was the same whatever the windows, and the estimate stopped wherever an early burst had set the
    highest bandwidth, at a quarter of the limit or less in many uploads, which were up to a quarter slower than with
    windows at the limit. The estimate now grows as long as the peer sends as much as the windows allow, up to the
    limit, which bounds what the streams can hold, see ``StreamReceiveWindow``. A peer that sends less, like one with
    a few small messages now and then, doesn't grow it.

    The estimate starts at HTTP/2's default window, and never shrinks. Once it reached the limit, no more PINGs are
    sent. A peer that doesn't answer the PING leaves it where it is.

    A sample counts the data from the end of the last measurement, like in grpc-go, which sends the next PING on the
    first data after the last ACK. When the windows limit the peer, it sends a burst of data per round trip, and the
    ACK of a PING sent along with one burst arrives about when the next one does: a sample from the end of the last
    measurement holds about one burst, wherever in a burst the measurements end. A sample that started only some bytes
    into a burst held just the rest of it, and fell short of the estimate. The PING is sent only once
    ``MIN_DATA_BEFORE_PING`` bytes arrived, which a DATA frame of the default size does at once, so a series of small
    calls gets few PINGs; the sample then also holds those few bytes from before.

    It's the size the receive windows of the connection's streams may grow to, see ``StreamReceiveWindow``.
    """

    def __init__(self, conn: h2.connection.H2Connection, limit: int):
        """
        :param conn: the h2 connection, which sends the PINGs
        :param limit: the largest estimate in bytes, at least HTTP/2's default window
        """
        self.conn = conn
        self.limit = limit
        self.bdp = min(DEFAULT_WINDOW_SIZE, limit)
        """The estimate in bytes."""
        self._measuring = False
        """Whether a PING was sent, and waits for its ACK."""
        self._sample = 0
        """The bytes received since the last measurement ended."""

    def eventsReceived(
        self, events: t.Iterable[h2.events.Event], streams: t.Container[int] | None = None
    ):
        """
        Counts the received data, and takes a sample when the PING's ACK arrives. The PING it may send is left in the
        connection's buffer, for the caller to write with the rest.

        :param events: the events of the received data
        :param streams: the IDs of the streams whose data counts, all by default
        """
        for event in events:
            if isinstance(event, h2.events.DataReceived):
                if streams is None or event.stream_id in streams:
                    self._dataReceived(event.flow_controlled_length)
            elif isinstance(event, h2.events.PingAckReceived) and event.ping_data == BDP_PING_DATA:
                self._pingAcknowledged()

    def _dataReceived(self, length: int):
        if length <= 0 or self.bdp >= self.limit:
            return
        self._sample += length
        if self._measuring or self._sample < MIN_DATA_BEFORE_PING:
            return
        try:
            self.conn.ping(BDP_PING_DATA)
        except h2.exceptions.ProtocolError:
            # the connection is closing
            return
        self._measuring = True

    def _pingAcknowledged(self):
        if not self._measuring:
            return
        self._measuring = False
        if self._sample >= 0.66 * self.bdp:
            self.bdp = min(self.limit, 2 * self._sample)
        self._sample = 0


class StreamReceiveWindow:
    """
    The receive window of one stream, which is opened once the stream's data was consumed, and grows while the
    consumer keeps up: when it had to wait for data since the window was last opened, the window is what limits the
    stream. Like TCP's slow start, the window then grows by as much as the consumer read meanwhile, which doubles it
    with every window the consumer reads, up to the connection's ``BdpEstimator.bdp``: a stream gets as much of a
    window as the round trip needs. What the estimate held back counts once the estimate grew, as long as the consumer
    keeps waiting for data, so the window follows the estimate right away.

    A consumer that never waits for data, since it's slower than the sender, keeps the window the stream started
    with. HTTP/2 can't shrink a stream's window again, so a consumer that stops reading holds up to the window its
    stream grew to: no more than the window the stream started with if it never read, and no more than that plus what
    it read otherwise.

    A proxy forwards the data to another HTTP/2 peer instead of reading it, see ``forwarded``. The peer has the data
    once it fit the peer's window, but counts as read only once the peer acknowledged it with a WINDOW_UPDATE frame,
    see ``acknowledged``: a peer that never acknowledges gets the data its own window holds, and the proxy's window
    doesn't grow. An acknowledgement doesn't prove that the peer read the data, see ``ForwardedData``, so a proxy's
    stream holds no more than the window it started with plus what the peer acknowledged.
    """

    def __init__(self, size: int):
        """
        :param size: the window the stream starts with, the receiver's ``SETTINGS_INITIAL_WINDOW_SIZE``
        """
        self.size = size
        """The window in bytes: how much the sender may send beyond what was consumed."""
        self._unacknowledged = 0
        """The bytes consumed or discarded since the window was last opened."""
        self._read = 0
        """The bytes the consumer read since the window was last opened, and those it read before, while it kept up,
        that the limit held back."""
        self._waited = False
        """Whether the consumer had to wait for data since the window was last opened."""

    def consumed(self, length: int, waited: bool, limit: int) -> int:
        """
        Called once the consumer read data of the stream.

        :param length: the flow-controlled length of the data
        :param waited: whether the consumer had to wait for the data, having read everything before
        :param limit: the size the window may grow to
        :return: the increment of the WINDOW_UPDATE frame to send for the stream, or 0 to send none
        """
        self._read += length
        return self.forwarded(length, waited, limit)

    def forwarded(self, length: int, waited: bool, limit: int) -> int:
        """
        Called once a proxy forwarded data of the stream to the next peer, which took it into its own window. It
        opens the window like consumed data, but counts the data as read only once the peer acknowledged it, see
        ``acknowledged``.

        :param length: the flow-controlled length of the data
        :param waited: whether the proxy had to wait for the data, having forwarded everything before
        :param limit: the size the window may grow to
        :return: the increment of the WINDOW_UPDATE frame to send for the stream, or 0 to send none
        """
        self._waited = self._waited or waited
        return self.discarded(length, limit)

    def acknowledged(self, length: int):
        """
        Called when the peer a proxy forwards the data to acknowledged forwarded data with a WINDOW_UPDATE frame for
        its stream, which is taken as the peer having read it, see ``ForwardedData``. The window grows by it the next
        time it's opened.

        :param length: the number of acknowledged bytes, no more than were forwarded and not acknowledged before
        """
        self._read += length

    def discarded(self, length: int, limit: int) -> int:
        """
        Called for data of the stream that no one reads, like the padding of DATA frames. It opens the window like
        consumed data, without growing it.

        Like grpc-go does, the window is opened once a quarter of it was consumed or discarded, which keeps the
        WINDOW_UPDATE frames few, and the sender sending: up to a quarter of the window stays unacknowledged, so the
        sender can send at least three quarters of it per round trip. With h2's half of the window, the data that
        stays unacknowledged held the sender to little more than half of the window per round trip, where the
        estimate of the bandwidth-delay product can't grow anymore. The growth goes along with the opening.

        :param length: the flow-controlled length of the data
        :param limit: the size the window may grow to
        :return: the increment of the WINDOW_UPDATE frame to send for the stream, or 0 to send none
        """
        self._unacknowledged += length
        if self._unacknowledged < self.size // 4:
            return 0
        if self._waited:
            growth = max(0, min(self._read, limit - self.size))
            self._read -= growth
        else:
            growth = self._read = 0
        increment = self._unacknowledged + growth
        self.size += growth
        self._unacknowledged = 0
        self._waited = False
        return increment


class ForwardedData:
    """
    Counts the data a proxy sent on a stream to the next peer, to tell which part of the peer's WINDOW_UPDATE frames
    for the stream acknowledges it, see ``StreamReceiveWindow.acknowledged``. A peer may open its window before it
    received anything, like a client that grows its windows with WINDOW_UPDATE frames: that doesn't show it read
    anything, so an increment counts only for data sent and not acknowledged yet.

    That is an upper bound of what the peer read, not a measurement. A WINDOW_UPDATE frame doesn't tell why the peer
    sent it, so one that covers sent data counts as an acknowledgement of it, also when the peer:

    * acknowledges data as it arrives, not once its application read it,
    * enlarges the window of the stream after data was sent on it, without having read that data,
    * sent the frame before the data reached it: data counts as sent once it was handed to the connection, not once
      the peer received it.

    Such a peer grows the proxy's window without reading. The limit of ``StreamReceiveWindow`` bounds that.
    """

    def __init__(self):
        self._unacknowledged = 0

    def sent(self, length: int):
        """
        :param length: the flow-controlled length of the data sent on the stream
        """
        self._unacknowledged += length

    def windowIncremented(self, increment: int) -> int:
        """
        :param increment: the increment of a WINDOW_UPDATE frame the peer sent for the stream
        :return: the bytes it acknowledges
        """
        acknowledged = min(increment, self._unacknowledged)
        self._unacknowledged -= acknowledged
        return acknowledged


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
