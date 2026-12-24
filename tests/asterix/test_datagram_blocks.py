"""A datagram's ASTERIX blocks must each be decoded as their own category.
Run: python -m unittest discover -s tests/asterix"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from prometheus_client import REGISTRY  # noqa: E402

import asterix_ingestor  # noqa: E402


def _block(cat: int, body: bytes = b"") -> bytes:
    """One data block: CAT, a two-octet length that counts the header, then the body."""
    return bytes([cat]) + (3 + len(body)).to_bytes(2, "big") + body


class _Parser:
    """Stand-in decoder that, like asterix4py 1.0.6, takes the category from
    the first octet of whatever it is given. It knows 48 and 62, returns one
    record per body octet, and nothing for any other category."""

    KNOWN = {48, 62}
    calls: list[bytes] = []

    def __init__(self, payload: bytes):
        _Parser.calls.append(payload)
        cat = payload[0]
        body = payload[3:]
        self._result = {}
        if cat in self.KNOWN:
            for i, octet in enumerate(body, start=1):
                self._result[i] = {"cat": cat, "010": {"SAC": 1, "SIC": 2},
                                   "040": {"TrkN": octet}}

    def get_result(self) -> dict:
        return self._result


def _unknown(cat: str) -> float:
    return REGISTRY.get_sample_value(
        "openddil_asterix_unknown_category_total", {"category": cat}) or 0.0


def _decoded(cat: str) -> float:
    return REGISTRY.get_sample_value(
        "openddil_asterix_records_decoded_total", {"category": cat}) or 0.0


class DatagramBlocks(unittest.TestCase):
    def setUp(self):
        _Parser.calls = []

    def test_each_block_goes_to_the_decoder_alone(self):
        a, b = _block(34, b"\x01"), _block(62, b"\x07")
        asterix_ingestor.decode_datagram(a + b, _Parser)
        self.assertEqual(_Parser.calls, [a, b])

    def test_a_leading_unknown_block_does_not_hide_the_next(self):
        envs = asterix_ingestor.decode_datagram(
            _block(34, b"\x01\x02") + _block(62, b"\x07"), _Parser)
        self.assertEqual([e["asterix_category"] for e in envs], [62])
        self.assertEqual(envs[0]["items"]["040"]["TrkN"], 7)

    def test_a_later_block_is_not_read_as_the_first_blocks_category(self):
        before = _unknown("34")
        envs = asterix_ingestor.decode_datagram(
            _block(48, b"\x05") + _block(34, b"\x01\x02"), _Parser)
        self.assertEqual([e["asterix_category"] for e in envs], [48])
        self.assertEqual(_unknown("34") - before, 1.0)

    def test_an_empty_block_is_not_counted_as_unknown(self):
        before = _unknown("34")
        envs = asterix_ingestor.decode_datagram(_block(34) + _block(62, b"\x07"), _Parser)
        self.assertEqual(len(envs), 1)
        self.assertEqual(_unknown("34"), before)

    def test_records_keep_wire_order_past_nine(self):
        body = bytes(range(1, 13))
        envs = asterix_ingestor.decode_datagram(_block(62, body), _Parser)
        self.assertEqual([e["items"]["040"]["TrkN"] for e in envs], list(body))
        self.assertEqual([e["record_index"] for e in envs], list(range(12)))

    def test_record_index_runs_across_blocks(self):
        envs = asterix_ingestor.decode_datagram(
            _block(62, b"\x01\x02") + _block(48, b"\x03"), _Parser)
        self.assertEqual([e["record_index"] for e in envs], [0, 1, 2])

    def test_bad_framing_drops_the_whole_datagram(self):
        good = _block(62, b"\x07")
        cases = {
            "runs past the end": good + bytes([62, 0, 9, 1]),
            "length below the header": good + bytes([62, 0, 2]),
            "header cut short": good + bytes([62, 0]),
        }
        for name, payload in cases.items():
            with self.subTest(name):
                _Parser.calls = []
                with self.assertRaises(ValueError) as cm:
                    asterix_ingestor.decode_datagram(payload, _Parser)
                self.assertEqual(_Parser.calls, [], "nothing is decoded from a badly framed datagram")
                self.assertIn("offset", str(cm.exception))

    def test_a_decoder_error_on_a_later_block_counts_nothing(self):
        # The listener drops the whole datagram when decode_datagram raises,
        # so the records of the blocks before the error are never published
        # and must not be counted as decoded, nor the unknown block as skipped.
        class _Raising(_Parser):
            def __init__(self, payload: bytes):
                if payload[0] == 99:
                    raise RuntimeError("decoder failed")
                super().__init__(payload)

        before = (_decoded("62"), _unknown("34"))
        payload = _block(34, b"\x01") + _block(62, b"\x07\x08") + _block(99, b"\x01")
        with self.assertRaises(RuntimeError):
            asterix_ingestor.decode_datagram(payload, _Raising)
        self.assertEqual((_decoded("62"), _unknown("34")), before)

    def test_a_whole_datagram_counts_its_records_and_skipped_blocks(self):
        before = (_decoded("62"), _unknown("34"))
        asterix_ingestor.decode_datagram(_block(34, b"\x01") + _block(62, b"\x07\x08"), _Parser)
        self.assertEqual((_decoded("62"), _unknown("34")), (before[0] + 2, before[1] + 1))


@unittest.skipUnless(importlib.util.find_spec("asterix4py"), "asterix4py not installed")
class WithTheDecoder(unittest.TestCase):
    def test_a_leading_cat034_block_does_not_drop_cat062(self):
        from fixtures.asterix_frames import sample_track_block  # noqa: PLC0415
        parser = asterix_ingestor._make_parser()
        envs = asterix_ingestor.decode_datagram(_block(34, b"\x00") + sample_track_block(), parser)
        self.assertEqual([e["asterix_category"] for e in envs], [62])


if __name__ == "__main__":
    unittest.main()
