import h2.events
import h2.exceptions
import pytest

from rolo.serving.twisted_h2 import (
    BDP_PING_DATA,
    DEFAULT_WINDOW_SIZE,
    MIN_DATA_BEFORE_PING,
    BdpEstimator,
    ForwardedData,
    StreamReceiveWindow,
)


class _Connection:
    """Records the PINGs an estimator sends, like an h2 connection would."""

    def __init__(self, closed: bool = False):
        self.pings = []
        self.closed = closed

    def ping(self, data: bytes):
        if self.closed:
            raise h2.exceptions.ProtocolError("connection closed")
        self.pings.append(data)


def _data(length: int, stream_id: int = 1) -> h2.events.DataReceived:
    return h2.events.DataReceived(stream_id=stream_id, data=b"", flow_controlled_length=length)


def _ack(data: bytes = BDP_PING_DATA) -> h2.events.PingAckReceived:
    return h2.events.PingAckReceived(ping_data=data)


class TestBdpEstimator:
    @staticmethod
    def _estimator(limit: int = 1024 * 1024, closed: bool = False):
        conn = _Connection(closed)
        return BdpEstimator(conn, limit), conn

    @staticmethod
    def _sample(estimator: BdpEstimator, length: int):
        """Receives ``length`` bytes, at least ``MIN_DATA_BEFORE_PING``, while a PING waits for its ACK."""
        estimator.eventsReceived([_data(length)])
        estimator.eventsReceived([_ack()])

    def test_starts_at_the_default_window(self):
        estimator, conn = self._estimator()

        assert estimator.bdp == DEFAULT_WINDOW_SIZE
        assert conn.pings == []

    def test_pings_once_enough_data_arrived(self):
        """A measurement starts once a DATA frame of the default size arrived. Data that arrives while the PING waits
        for its ACK goes into the sample, without another PING."""
        estimator, conn = self._estimator()

        estimator.eventsReceived([_data(10_000), _data(MIN_DATA_BEFORE_PING - 10_001)])
        assert conn.pings == []

        estimator.eventsReceived([_data(1), _data(1000)])
        estimator.eventsReceived([_data(1000)])
        assert conn.pings == [BDP_PING_DATA]

    def test_grows_to_twice_a_sample_close_to_the_estimate(self):
        estimator, conn = self._estimator()

        self._sample(estimator, 50_000)

        assert estimator.bdp == 100_000

        # the next sample needs to come close to the new estimate
        self._sample(estimator, 70_000)
        assert estimator.bdp == 140_000
        assert conn.pings == [BDP_PING_DATA] * 2

    def test_small_sample_keeps_the_estimate(self):
        estimator, conn = self._estimator()

        self._sample(estimator, 40_000)

        assert estimator.bdp == DEFAULT_WINDOW_SIZE
        assert conn.pings == [BDP_PING_DATA]

    def test_sample_holds_the_data_since_the_last_measurement(self):
        """The data before the PING counts too, so a sample holds a whole burst of data, also when the PING waited for
        more data than its first frame."""
        estimator, conn = self._estimator()

        estimator.eventsReceived([_data(10_000), _data(10_000)])
        assert conn.pings == [BDP_PING_DATA]
        estimator.eventsReceived([_data(30_000), _ack()])

        assert estimator.bdp == 100_000

    def test_small_traffic_doesnt_hold_back_the_next_burst(self):
        """Samples of a trickle of small messages don't grow the estimate, and don't delay the measurement of the
        first burst after them either."""
        estimator, conn = self._estimator()
        for _ in range(20):
            estimator.eventsReceived([_data(1024)] * 16 + [_ack()])
        assert estimator.bdp == DEFAULT_WINDOW_SIZE
        assert len(conn.pings) == 20

        estimator.eventsReceived([_data(16384)] * 3 + [_ack()])

        assert estimator.bdp == 2 * 3 * 16384

    def test_stops_at_the_limit(self):
        estimator, conn = self._estimator(limit=100_000)

        self._sample(estimator, 60_000)

        assert estimator.bdp == 100_000
        estimator.eventsReceived([_data(DEFAULT_WINDOW_SIZE)])
        assert conn.pings == [BDP_PING_DATA]

    def test_limit_of_the_default_window_sends_no_pings(self):
        estimator, conn = self._estimator(limit=DEFAULT_WINDOW_SIZE)

        estimator.eventsReceived([_data(DEFAULT_WINDOW_SIZE)])

        assert conn.pings == []
        assert estimator.bdp == DEFAULT_WINDOW_SIZE

    def test_counts_only_the_given_streams(self):
        """``GrpcH2Connection`` counts the data of gRPC calls only, whose windows grow."""
        estimator, conn = self._estimator()

        estimator.eventsReceived([_data(DEFAULT_WINDOW_SIZE, stream_id=3)], streams={1})
        assert conn.pings == []

        estimator.eventsReceived([_data(50_000), _data(30_000, stream_id=3), _ack()], streams={1})
        assert estimator.bdp == 100_000

    def test_ignores_other_pings(self):
        """The ACK of another PING, like the one ``GrpcH2Connection`` sends to idle clients, takes no sample."""
        estimator, conn = self._estimator()
        estimator.eventsReceived([_data(60_000)])

        estimator.eventsReceived([_ack(b"rolo-idl")])

        assert estimator.bdp == DEFAULT_WINDOW_SIZE
        estimator.eventsReceived([_ack()])
        assert estimator.bdp == 120_000

    def test_unexpected_ack_is_ignored(self):
        estimator, conn = self._estimator()

        estimator.eventsReceived([_ack()])

        assert estimator.bdp == DEFAULT_WINDOW_SIZE
        assert conn.pings == []

    def test_closed_connection(self):
        estimator, conn = self._estimator(closed=True)

        estimator.eventsReceived([_data(60_000), _ack()])

        assert estimator.bdp == DEFAULT_WINDOW_SIZE


class TestStreamReceiveWindow:
    LIMIT = 1024 * 1024

    def test_opens_once_a_quarter_was_consumed(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.consumed(15_000, waited=False, limit=self.LIMIT) == 0
        assert window.consumed(2_000, waited=False, limit=self.LIMIT) == 17_000
        assert window.size == DEFAULT_WINDOW_SIZE

    def test_grows_by_what_was_read_since_the_consumer_waited(self):
        """The consumer had to wait for data since the window was last opened: everything it read meanwhile counts,
        and the growth goes along with the next opening of the window."""
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.consumed(10_000, waited=True, limit=self.LIMIT) == 0
        assert window.consumed(10_000, waited=False, limit=self.LIMIT) == 2 * 20_000

        assert window.size == DEFAULT_WINDOW_SIZE + 20_000

    def test_doubles_with_every_window_read_while_waiting(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.consumed(DEFAULT_WINDOW_SIZE, waited=True, limit=self.LIMIT) == 2 * 65535
        assert window.size == 2 * DEFAULT_WINDOW_SIZE

    def test_the_wait_counts_until_the_window_is_opened(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)
        window.consumed(40_000, waited=True, limit=self.LIMIT)
        assert window.size == DEFAULT_WINDOW_SIZE + 40_000

        assert window.consumed(60_000, waited=False, limit=self.LIMIT) == 60_000

        assert window.size == DEFAULT_WINDOW_SIZE + 40_000

    def test_grows_up_to_the_limit(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.consumed(40_000, waited=True, limit=70_000) == 40_000 + 4_465
        assert window.size == 70_000

        assert window.consumed(40_000, waited=True, limit=70_000) == 40_000
        assert window.size == 70_000

    def test_grows_with_the_limit(self):
        """What the limit held back counts once the limit grew, while the consumer keeps waiting."""
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)
        window.consumed(40_000, waited=True, limit=DEFAULT_WINDOW_SIZE)
        assert window.size == DEFAULT_WINDOW_SIZE

        window.consumed(40_000, waited=True, limit=200_000)

        assert window.size == DEFAULT_WINDOW_SIZE + 80_000

    def test_what_the_limit_held_back_is_dropped_once_the_consumer_stops_waiting(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)
        window.consumed(40_000, waited=True, limit=DEFAULT_WINDOW_SIZE)
        window.consumed(40_000, waited=False, limit=DEFAULT_WINDOW_SIZE)

        window.consumed(40_000, waited=True, limit=200_000)

        assert window.size == DEFAULT_WINDOW_SIZE + 40_000

    @pytest.mark.parametrize("limit", [DEFAULT_WINDOW_SIZE, LIMIT])
    def test_a_consumer_that_never_waits_keeps_the_window(self, limit):
        """A consumer that is slower than the sender always finds data waiting for it."""
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        for _ in range(10):
            assert window.consumed(DEFAULT_WINDOW_SIZE, waited=False, limit=limit) == 65535

        assert window.size == DEFAULT_WINDOW_SIZE

    def test_discarded_data_opens_the_window_without_growing_it(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.discarded(40_000, limit=self.LIMIT) == 40_000

        assert window.size == DEFAULT_WINDOW_SIZE

    def test_discarded_data_doesnt_count_as_read(self):
        """Like the padding a client sends to a handler that read once: the window grows by what was read only."""
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.consumed(1_000, waited=True, limit=self.LIMIT) == 0
        assert window.discarded(40_000, limit=self.LIMIT) == 41_000 + 1_000

        assert window.size == DEFAULT_WINDOW_SIZE + 1_000

    def test_forwarded_data_counts_as_read_once_acknowledged(self):
        """A proxy's window grows by what the next peer acknowledged, not by what fit the peer's window."""
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)

        assert window.forwarded(20_000, waited=True, limit=self.LIMIT) == 20_000
        assert window.size == DEFAULT_WINDOW_SIZE

        window.acknowledged(15_000)
        assert window.forwarded(20_000, waited=True, limit=self.LIMIT) == 20_000 + 15_000
        assert window.size == DEFAULT_WINDOW_SIZE + 15_000

    def test_acknowledged_data_grows_the_window_only_while_waiting(self):
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)
        window.acknowledged(40_000)

        assert window.forwarded(20_000, waited=False, limit=self.LIMIT) == 20_000

        assert window.size == DEFAULT_WINDOW_SIZE


class TestForwardedData:
    def test_acknowledges_what_was_sent(self):
        forwarded = ForwardedData()
        forwarded.sent(10_000)
        forwarded.sent(5_000)

        assert forwarded.windowIncremented(12_000) == 12_000
        assert forwarded.windowIncremented(12_000) == 3_000
        assert forwarded.windowIncremented(12_000) == 0

    def test_window_opened_ahead_acknowledges_nothing(self):
        """A peer that grows its window before it received anything didn't read anything."""
        forwarded = ForwardedData()

        assert forwarded.windowIncremented(1024 * 1024) == 0
        forwarded.sent(10_000)
        assert forwarded.windowIncremented(4_000) == 4_000

    def test_window_enlarged_after_data_counts_as_acknowledged(self):
        """A WINDOW_UPDATE frame doesn't tell why the peer sent it: one that enlarges the window after data was sent
        can't be told from one that acknowledges that data, so it counts, but for no more than was sent."""
        forwarded = ForwardedData()
        forwarded.sent(DEFAULT_WINDOW_SIZE)

        assert forwarded.windowIncremented(16_384) == 16_384
        assert forwarded.windowIncremented(1024 * 1024) == DEFAULT_WINDOW_SIZE - 16_384
        assert forwarded.windowIncremented(1024 * 1024) == 0

    def test_enlarged_window_grows_the_proxys_window_up_to_the_limit(self):
        """A peer that holds a full window without reading it, and then enlarges its window, grows the window of the
        proxy that forwards to it like one that read: by no more than was sent to it, and never beyond the limit."""
        limit = 2 * DEFAULT_WINDOW_SIZE
        forwarded = ForwardedData()
        window = StreamReceiveWindow(DEFAULT_WINDOW_SIZE)
        # the peer took all of its window right away, the last of it since the proxy's window was opened
        forwarded.sent(DEFAULT_WINDOW_SIZE)
        assert window.forwarded(10_000, waited=True, limit=limit) == 0

        window.acknowledged(forwarded.windowIncremented(16_384))
        assert window.forwarded(10_000, waited=False, limit=limit) == 20_000 + 16_384
        assert window.size == DEFAULT_WINDOW_SIZE + 16_384

        forwarded.sent(10 * DEFAULT_WINDOW_SIZE)
        assert window.forwarded(10_000, waited=True, limit=limit) == 0
        window.acknowledged(forwarded.windowIncremented(10 * DEFAULT_WINDOW_SIZE))
        window.forwarded(20_000, waited=False, limit=limit)
        assert window.size == limit
