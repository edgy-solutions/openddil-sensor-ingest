"""The ASTERIX decoder must exit when its Kafka writes fail.
Run: python -m unittest discover -s tests/asterix"""
from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from confluent_kafka import KafkaError  # noqa: E402

import asterix_ingestor  # noqa: E402


class _Producer:
    """Stand-in producer: poll() delivers a timed-out failure to the callback."""

    def __init__(self):
        self.callback = None

    def produce(self, topic, key=None, value=None, callback=None):  # noqa: ANN001
        self.callback = callback

    def poll(self, timeout=0):  # noqa: ANN001
        if self.callback is not None:
            cb, self.callback = self.callback, None
            cb(KafkaError(KafkaError._MSG_TIMED_OUT), mock.Mock())

    def flush(self, timeout=None):  # noqa: ANN001
        return 0


class _Socket:
    """Returns one datagram, then asks for shutdown and times out."""

    def __init__(self):
        self.calls = 0

    def recvfrom(self, n):  # noqa: ANN001
        self.calls += 1
        if self.calls == 1:
            return b"\x00", ("127.0.0.1", 1)
        asterix_ingestor._shutdown.set()
        raise socket.timeout()

    def close(self):
        pass


class _HeldProducer(_Producer):
    """Stand-in producer that says it still holds some records."""

    def __init__(self, held):
        super().__init__()
        self.held = held

    def __len__(self):
        return self.held


class _Base(unittest.TestCase):
    def setUp(self):
        asterix_ingestor._shutdown.clear()
        asterix_ingestor._producer = None

    def tearDown(self):
        asterix_ingestor._shutdown.clear()
        asterix_ingestor._producer = None


class RunExitsOnDeliveryFailure(_Base):
    def test_failed_delivery_exits_70(self):
        prod = _Producer()
        with mock.patch.object(asterix_ingestor, "start_http_server"), \
                mock.patch.object(asterix_ingestor, "_make_parser"), \
                mock.patch.object(asterix_ingestor, "_build_producer", return_value=prod), \
                mock.patch.object(asterix_ingestor, "_open_socket", return_value=_Socket()), \
                mock.patch.object(asterix_ingestor, "decode_datagram",
                                  return_value=[{"items": {}}]), \
                mock.patch.object(asterix_ingestor.signal, "signal"), \
                mock.patch.object(asterix_ingestor, "_exit_process", create=True) as ex:
            asterix_ingestor.run()
        ex.assert_called_once_with(70)

    def test_the_exit_line_gives_the_records_still_held(self):
        prod = _HeldProducer(4)
        with mock.patch.object(asterix_ingestor, "start_http_server"), \
                mock.patch.object(asterix_ingestor, "_make_parser"), \
                mock.patch.object(asterix_ingestor, "_build_producer", return_value=prod), \
                mock.patch.object(asterix_ingestor, "_open_socket", return_value=_Socket()), \
                mock.patch.object(asterix_ingestor, "decode_datagram",
                                  return_value=[{"items": {}}]), \
                mock.patch.object(asterix_ingestor.signal, "signal"), \
                mock.patch.object(asterix_ingestor, "_exit_process") as ex, \
                self.assertLogs(asterix_ingestor.logger, level="CRITICAL") as logs:
            asterix_ingestor.run()
        ex.assert_called_once_with(70)
        self.assertTrue(
            any("lost with this exit: 4" in line for line in logs.output), logs.output)
        self.assertTrue(
            any("by its own count and not an exact count of the loss, lost with this exit: 4"
                in line for line in logs.output), logs.output)


class ErrorCallbackTests(_Base):
    def _count(self):
        return asterix_ingestor.KAFKA_CLIENT_ERRORS._value.get()

    def test_fatal_exits_and_counts(self):
        before = self._count()
        with mock.patch.object(asterix_ingestor, "_exit_process") as ex:
            asterix_ingestor._error_cb(KafkaError(KafkaError._FATAL, fatal=False))
        ex.assert_called_once_with(70)
        self.assertEqual(self._count(), before + 1)

    def test_fatal_flag_alone_exits(self):
        # The error's own fatal flag, with a code that is not the fatal code.
        before = self._count()
        with mock.patch.object(asterix_ingestor, "_exit_process") as ex:
            asterix_ingestor._error_cb(KafkaError(KafkaError._TRANSPORT, fatal=True))
        ex.assert_called_once_with(70)
        self.assertEqual(self._count(), before + 1)

    def test_fatal_exit_line_gives_the_records_still_held(self):
        asterix_ingestor._producer = _HeldProducer(7)
        with mock.patch.object(asterix_ingestor, "_exit_process"), \
                self.assertLogs(asterix_ingestor.logger, level="CRITICAL") as logs:
            asterix_ingestor._error_cb(KafkaError(KafkaError._FATAL, fatal=True))
        self.assertTrue(
            any("lost with this exit: 7" in line for line in logs.output), logs.output)
        self.assertTrue(
            any("by its own count and not an exact count of the loss, lost with this exit: 7"
                in line for line in logs.output), logs.output)

    def test_transient_counts_without_exit(self):
        before = self._count()
        with mock.patch.object(asterix_ingestor, "_exit_process") as ex:
            asterix_ingestor._error_cb(KafkaError(KafkaError._TRANSPORT))
        ex.assert_not_called()
        self.assertEqual(self._count(), before + 1)


class DeliveryCallbackTests(_Base):
    def test_success_does_not_exit(self):
        with mock.patch.object(asterix_ingestor, "_exit_process") as ex:
            asterix_ingestor._on_delivery(None, mock.Mock())
        ex.assert_not_called()

    def test_failed_delivery_line_gives_the_records_still_held(self):
        asterix_ingestor._producer = _HeldProducer(12)
        with mock.patch.object(asterix_ingestor, "_exit_process") as ex, \
                self.assertLogs(asterix_ingestor.logger, level="CRITICAL") as logs:
            asterix_ingestor._on_delivery(
                KafkaError(KafkaError._MSG_TIMED_OUT), mock.Mock())
        ex.assert_called_once_with(70)
        self.assertTrue(
            any("lost with this exit: 12" in line for line in logs.output), logs.output)
        self.assertTrue(
            any("by its own count and not an exact count of the loss, lost with this exit: 12"
                in line for line in logs.output), logs.output)

    def test_held_count_is_unknown_without_a_producer_or_a_length(self):
        self.assertEqual(asterix_ingestor._held_count(), "unknown")
        asterix_ingestor._producer = _Producer()   # no len()
        self.assertEqual(asterix_ingestor._held_count(), "unknown")


class BuildProducerTests(_Base):
    def test_conf_carries_error_cb(self):
        seen = {}

        class _P:
            def __init__(self, conf):
                seen.update(conf)

            def list_topics(self, timeout=None):  # noqa: ANN001
                return None

        with mock.patch.object(asterix_ingestor, "Producer", _P):
            asterix_ingestor._build_producer()
        self.assertIs(seen.get("error_cb"), asterix_ingestor._error_cb)


if __name__ == "__main__":
    unittest.main()
