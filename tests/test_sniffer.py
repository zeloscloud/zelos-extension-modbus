"""The listen-only frame finder, on literal bus bytes."""

from __future__ import annotations

from zelos_extension_modbus.constants import RegisterType
from zelos_extension_modbus.sniffer import (
    ECHO_WINDOW_NS,
    IDLE_NS,
    REPLY_WINDOW_NS,
    Seen,
    Sniffer,
)

MS = 1_000_000


def crc(body: bytes) -> bytes:
    """CRC-16/MODBUS, low byte first. Bitwise, so it shares no table with the code under test."""
    reg = 0xFFFF
    for byte in body:
        reg ^= byte
        for _ in range(8):
            reg = reg >> 1 ^ 0xA001 if reg & 1 else reg >> 1
    return body + reg.to_bytes(2, "little")


def frame(text: str) -> bytes:
    return crc(bytes.fromhex(text))


def heard(*chunks: bytes, sniffer: Sniffer | None = None) -> tuple[list[Seen], Sniffer]:
    """Feed ``chunks`` 10 ms apart, then let the line idle (a short reply waits for that)."""
    sniffer = sniffer or Sniffer()
    seen = []
    for i, chunk in enumerate(chunks):
        seen += sniffer.feed(chunk, i * 10 * MS)
    seen += sniffer.feed(b"", len(chunks) * 10 * MS + IDLE_NS)
    return seen, sniffer


def values(seen: list[Seen]) -> list[tuple[int, str, int, tuple]]:
    return [(s.unit, s.type, s.address, s.values) for s in seen]


READ = bytes.fromhex("010300000001840a")  # bench: unit 1, holding wire 0, 1 register
REPLY = bytes.fromhex("0103020007f986")


def test_crc_matches_bus_bytes():
    assert frame("010300000001") == READ
    assert frame("0103020007") == REPLY


def test_read_reply_is_paired_with_its_request():
    seen, sniffer = heard(READ, REPLY)
    assert values(seen) == [(1, RegisterType.HOLDING, 0, (7,))]
    assert seen[0].time_ns == 10 * MS
    assert (sniffer.requests, sniffer.replies, sniffer.other_bytes) == (1, 1, 0)


def test_every_function_code():
    bits = (True, False, True, False, False, False, False, False, False, True)
    cases = [
        ("02 01 000a 000a", "02 01 02 05 02", RegisterType.COIL, 10, bits),
        ("02 02 0000 0003", "02 02 01 05", RegisterType.DISCRETE_INPUT, 0, bits[:3]),
        ("02 04 0010 0002", "02 04 04 1234 abcd", RegisterType.INPUT, 16, (0x1234, 0xABCD)),
        ("02 0f 0004 000a 02 ff 03", "02 0f 0004 000a", RegisterType.COIL, 4, (True,) * 10),
        ("02 10 0005 0002 04 0001 0002", "02 10 0005 0002", RegisterType.HOLDING, 5, (1, 2)),
    ]
    for request, reply, table, address, expected in cases:
        seen, _ = heard(frame(request), frame(reply))
        assert values(seen) == [(2, table, address, expected)], request


def test_read_write_multiple_gives_the_write_then_the_read():
    request = frame("08 17 0003 0002 0010 0001 02 00ff")
    seen, _ = heard(request, frame("08 17 04 000a 000b"))
    assert values(seen) == [
        (8, RegisterType.HOLDING, 16, (0xFF,)),
        (8, RegisterType.HOLDING, 3, (10, 11)),
    ]


def test_exception_reply_confirms_nothing():
    seen, sniffer = heard(READ, frame("018302"))
    assert seen == [] and sniffer.replies == 1


def test_glued_and_split_frames():
    stream = READ + REPLY + READ + REPLY
    glued, _ = heard(stream)
    split, _ = heard(stream[:3], stream[3:11], stream[11:12], stream[12:])
    assert len(glued) == len(split) == 2


def test_garbage_is_skipped_and_counted():
    seen, sniffer = heard(b"\xff\x00\x13" + READ + REPLY)
    assert len(seen) == 1 and sniffer.other_bytes == 3


def test_stray_byte_is_dropped_once_the_line_idles():
    sniffer = Sniffer()
    assert sniffer.feed(b"\x01", 0) == []
    assert sniffer.feed(b"", IDLE_NS) == []
    assert sniffer.other_bytes == 1
    assert len(sniffer.feed(READ + REPLY, 2 * IDLE_NS)) == 1


def test_reply_without_its_request_is_dropped():
    seen, sniffer = heard(REPLY, READ, REPLY)
    assert len(seen) == 1 and sniffer.replies == 2


def test_reply_pairs_with_the_request_heard_last():
    other = frame("010300640001")
    seen, sniffer = heard(READ, other, frame("0103020063"))
    assert values(seen) == [(1, RegisterType.HOLDING, 100, (99,))]
    assert sniffer.requests == 2


WRITE = frame("01 06 0001 0003")


def test_single_write_is_confirmed_by_an_echo_that_follows_at_once():
    """The echo is byte for byte the master sending it again: only timing tells them apart."""
    seen, sniffer = heard(WRITE, WRITE)
    assert values(seen) == [(1, RegisterType.HOLDING, 1, (3,))]
    assert (sniffer.requests, sniffer.replies) == (1, 1)
    seen, _ = heard(frame("01 05 0007 ff00"), frame("01 05 0007 ff00"))
    assert values(seen) == [(1, RegisterType.COIL, 7, (True,))]


def test_single_write_tracing_can_be_turned_off_and_the_windows_set():
    seen, sniffer = heard(WRITE, WRITE, sniffer=Sniffer(single_writes=False))
    assert seen == [] and (sniffer.requests, sniffer.replies) == (2, 0)
    seen, _ = heard(WRITE, WRITE, sniffer=Sniffer(echo_window_ns=5 * MS))  # the echo: +10 ms
    assert seen == []
    sniffer = Sniffer(reply_window_ns=50 * MS, echo_window_ns=5000 * MS)
    assert sniffer.echo_window_ns == 50 * MS  # never longer than the reply window
    sniffer.feed(READ, 0)
    assert sniffer.feed(REPLY, 60 * MS) == [] and sniffer.late == {1}


def test_single_write_sent_again_after_a_timeout_is_a_retry():
    sniffer = Sniffer()
    assert sniffer.feed(WRITE, 0) == []
    sniffer.feed(b"", ECHO_WINDOW_NS)  # the reader keeps reading: nothing came
    assert sniffer.feed(WRITE, ECHO_WINDOW_NS + 10 * MS) == []
    assert (sniffer.requests, sniffer.replies) == (2, 0)
    assert len(sniffer.feed(WRITE, ECHO_WINDOW_NS + 30 * MS)) == 1  # now the device's echo


def test_reader_that_was_away_cannot_time_an_echo():
    # A write and what follows it, read in one go after a second away: echo or retry?
    sniffer = Sniffer()
    sniffer.feed(b"", 0)
    assert sniffer.feed(WRITE + WRITE, 1000 * MS) == []
    assert (sniffer.requests, sniffer.replies) == (2, 0)


def test_reader_stopped_mid_read_cannot_time_an_echo():
    # The read in flight returns late with the first byte; the rest follows at once.
    # What bounds the gap is when the read before each one began, not when it returned.
    sniffer = Sniffer()
    assert sniffer.feed(WRITE[:1], 1000 * MS, since_ns=0) == []
    assert sniffer.feed(WRITE[1:] + WRITE, 1001 * MS, since_ns=0) == []
    assert (sniffer.requests, sniffer.replies) == (2, 0)


def test_reply_equal_to_the_start_of_its_request_still_decodes():
    # Holding wire 512 reading 0: the reply's first 5 bytes are the request's.
    seen, _ = heard(frame("01 03 0200 0001"), frame("01 03 02 0000"))
    assert values(seen) == [(1, RegisterType.HOLDING, 512, (0,))]


def test_coil_reply_shaped_like_a_request_is_settled_by_timing():
    # 24 coils answered with 3 data bytes: 8 bytes, and a valid read-coils request as well.
    request, lookalike = frame("01 01 0300 0018"), frame("01 01 03 00 03 00")
    coils = (False,) * 8 + (True, True) + (False,) * 14
    seen, _ = heard(request, lookalike)
    assert values(seen) == [(1, RegisterType.COIL, 0x300, coils)]
    sniffer = Sniffer()
    sniffer.feed(request, 0)
    assert sniffer.feed(lookalike, 200 * MS) == [] and sniffer.requests == 2
    # The read itself, repeated byte for byte, is the master's retry however soon.
    seen, sniffer = heard(request, request)
    assert seen == [] and sniffer.requests == 2


def test_request_whose_first_bytes_pass_as_a_reply():
    # Unit 4 reading wire 688: the first 7 bytes are a CRC-valid one-register reply.
    request = frame("04 03 02b0 0001")
    assert frame("04 03 02 b000") == request[:7]
    sniffer = Sniffer()
    assert sniffer.feed(request, 0) == []
    assert sniffer.feed(request[:7], 200 * MS) == []  # a retry, split by the reader
    assert sniffer.feed(request[7:], 201 * MS) == []
    assert (sniffer.requests, sniffer.replies) == (2, 0)
    seen = sniffer.feed(frame("04 03 02 1234"), 220 * MS)
    assert values(seen) == [(4, RegisterType.HOLDING, 688, (0x1234,))]
    # The retry again, its last byte lost: 7 bytes that pass as the reply to the first.
    seen, _ = heard(request, request[:7])
    assert seen == []


def test_request_is_not_held_back_as_the_reply_to_an_unanswered_one():
    # The second request's third byte (0x0C) is the first one's expected byte count.
    first, second = frame("01 03 0c00 0006"), frame("01 03 0c06 0006")
    reply = frame("01 03 0c" + "0001" * 6)
    sniffer = Sniffer()
    assert sniffer.feed(first, 0) == []
    assert sniffer.feed(second, 200 * MS) == []
    seen = sniffer.feed(reply, 200 * MS + 2 * IDLE_NS)  # a slow device
    assert values(seen) == [(1, RegisterType.HOLDING, 0x0C06, (1,) * 6)]
    assert (sniffer.requests, sniffer.other_bytes) == (2, 0)


def test_reply_after_a_corrupted_request_is_not_decoded():
    corrupt = bytearray(frame("01 03 0064 0001"))
    corrupt[-1] ^= 0xFF
    seen, sniffer = heard(READ, bytes(corrupt), frame("01 03 02 0063"))
    assert seen == [] and sniffer.other_bytes == 8


def test_short_reply_is_held_only_until_it_cannot_be_a_request():
    # 7 bytes whose value and CRC read as a legal quantity: a request could still be starting.
    request, reply = frame("04 03 0005 0001"), frame("04 03 02 0100")
    assert 1 <= int.from_bytes(reply[4:6], "big") <= 125
    sniffer = Sniffer()
    assert sniffer.feed(request, 0) == sniffer.feed(reply, 10 * MS) == []
    seen = sniffer.feed(request[:2], 60 * MS)  # the next request begins: 8 bytes, no valid CRC
    assert [(s.time_ns, s.values) for s in seen] == [(10 * MS, (0x0100,))]


def test_reply_past_the_window_is_counted_not_decoded():
    sniffer = Sniffer()
    sniffer.feed(READ, 0)
    assert sniffer.feed(REPLY, REPLY_WINDOW_NS + MS) == []
    assert sniffer.late == {1} and sniffer.replies == 1


def test_impossible_length_does_not_stall_a_busy_bus():
    sniffer = Sniffer()
    sniffer.feed(bytes.fromhex("01 10 0000 0001 ff"), 0)  # FC 16 claiming 255 data bytes
    seen = [s for i in range(50) for s in sniffer.feed(READ + REPLY, (i + 1) * 10 * MS)]
    assert len(seen) == 50 and sniffer.other_bytes == 7 and not sniffer._buffer


def test_broadcast_write_has_no_reply():
    seen, sniffer = heard(frame("000600010003"), READ, REPLY)
    assert len(seen) == 1 and sniffer.requests == 2
