#
# This file is part of LitePCIe.
#
# Copyright (c) 2026 Enjoy-Digital <enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest
import random

from litex.gen import *

from litepcie.phy.axis_adapters import SAxisRQAdapter


def _rq_header(data, tuser):
    dwlen = data & 0x3FF
    req_class = (((data >> 30) & 0x3) << 5) | ((data >> 24) & 0x1F)
    if req_class == 0b0000000:
        reqtype = 0b0000
    elif req_class == 0b0000001:
        reqtype = 0b0111
    elif req_class == 0b0100000:
        reqtype = 0b0001
    elif ((data >> 24) & 0xFF) == 0b00000010:
        reqtype = 0b0010
    elif ((data >> 24) & 0xFF) == 0b01000010:
        reqtype = 0b0011
    elif ((data >> 24) & 0xFF) == 0b00000100:
        reqtype = 0b1000
    elif ((data >> 24) & 0xFF) == 0b01000100:
        reqtype = 0b1010
    elif ((data >> 24) & 0xFF) == 0b00000101:
        reqtype = 0b1001
    elif ((data >> 24) & 0xFF) == 0b01000101:
        reqtype = 0b1011
    else:
        reqtype = 0b1111

    poisoning = ((data >> 14) & 1) | ((tuser >> 1) & 1)
    requesterid = (data >> 48) & 0xFFFF
    tag = (data >> 40) & 0xFF
    tc = (data >> 20) & 0x7
    attr = (data >> 12) & 0x3
    ecrc = ((data >> 15) & 1) | (tuser & 1)

    header = 0
    header |= dwlen
    header |= reqtype << 11
    header |= poisoning << 15
    header |= requesterid << 16
    header |= tag << 32
    header |= tc << 57
    header |= attr << 60
    header |= ecrc << 63
    return header


def _rq_256_first_beat_data(data, tuser):
    is_4dw = (data >> 29) & 0x1
    if is_4dw:
        addr_low  = (data >> 96)  & 0xFFFFFFFF
        addr_high = (data >> 64)  & 0xFFFFFFFF
        payload   = (data >> 128) & ((1 << 128) - 1)
    else:
        addr_low  = (data >> 64) & 0xFFFFFFFF
        addr_high = 0
        payload   = (data >> 96) & ((1 << 128) - 1)

    return (
        (payload << 128) |
        (_rq_header(data, tuser) << 64) |
        (addr_high << 32) |
        addr_low
    )


def _rq_256_first_beat_keep(data, keep):
    tkeep_or = sum((((keep >> (4*i)) & 0x1) << i) for i in range(8))
    if (data >> 29) & 0x1:
        return tkeep_or
    return 1 | ((tkeep_or & 0x7F) << 1)


def _rq_512_first_beat_data(data, tuser):
    is_4dw = (data >> 29) & 0x1
    if is_4dw:
        addr_low  = (data >> 96)  & 0xFFFFFFFF
        addr_high = (data >> 64)  & 0xFFFFFFFF
        payload   = (data >> 128) & ((1 << 384) - 1)
    else:
        addr_low  = (data >> 64) & 0xFFFFFFFF
        addr_high = 0
        payload   = (data >> 96) & ((1 << 384) - 1)

    return (
        (payload << 128) |
        (_rq_header(data, tuser) << 64) |
        (addr_high << 32) |
        addr_low
    )


def _rq_512_keep_or(keep):
    return sum((((keep >> (4*i)) & 0x1) << i) for i in range(16))


def _rq_512_first_beat_keep(data, keep):
    tkeep_or = _rq_512_keep_or(keep)
    if (data >> 29) & 0x1:
        return tkeep_or
    return 1 | ((tkeep_or & 0x7FFF) << 1)


class TestSAxisRQAdapter(unittest.TestCase):
    def _run_poison_ecrc_matrix_case(self, data_width, poison_data, poison_user, ecrc_data, ecrc_user):
        dut = SAxisRQAdapter(data_width)
        beats = []

        data = int("0123456789abcdeffedcba9876543210" * (data_width // 128), 16)
        data &= ~(0x3 << 30)  # read request class to keep single-beat behavior
        data &= ~(1 << 14)
        data &= ~(1 << 15)
        data |= (poison_data & 0x1) << 14
        data |= (ecrc_data & 0x1) << 15
        data &= ~0x3FF
        data |= 1

        tuser = ((poison_user & 0x1) << 1) | (ecrc_user & 0x1)
        tkeep = (1 << (data_width // 8)) - 1

        @passive
        def monitor():
            for _ in range(8):
                if (yield dut.m_axis_tvalid):
                    beats.append((yield dut.m_axis_tdata))
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data)
            yield dut.s_axis_tkeep.eq(tkeep)
            yield dut.s_axis_tuser.eq(tuser)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertGreaterEqual(len(beats), 1)
        return beats[0]

    def test_128_read_single_beat(self):
        dut = SAxisRQAdapter(128)
        data = 0x0123456789ABCDEFFEDCBA9876543210
        data &= ~(0x7 << 29)  # read, 3DW
        data &= ~0x3FF
        data |= 0x010  # dwlen
        tuser = 0b1000

        beats = []

        @passive
        def monitor():
            for _ in range(8):
                if (yield dut.m_axis_tvalid):
                    beats.append(((yield dut.m_axis_tdata), (yield dut.m_axis_tkeep), (yield dut.m_axis_tlast), (yield dut.m_axis_tuser)))
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data)
            yield dut.s_axis_tkeep.eq(0xFFFF)
            yield dut.s_axis_tuser.eq(tuser)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertEqual(len(beats), 1)
        out_data, out_keep, out_last, out_user = beats[0]
        expected_data = ((data >> 64) & 0xFFFFFFFF)
        expected_data |= _rq_header(data, tuser) << 64
        self.assertEqual(out_data, expected_data)
        self.assertEqual(out_keep, 0xF)
        self.assertEqual(out_last, 1)
        self.assertEqual(out_user & 0xFF, (((data >> 36) & 0xF) << 4) | ((data >> 32) & 0xF))

    def test_128_write_single_beat_delayed_last(self):
        dut = SAxisRQAdapter(128)
        data = 0x0F1E2D3C4B5A69788796A5B4C3D2E1F1
        data &= ~(0x3 << 30)
        data |= (0x1 << 30)  # write
        data &= ~0x3
        data |= 0x1          # trigger delayed-last path

        beats = []

        @passive
        def monitor():
            for _ in range(10):
                if (yield dut.m_axis_tvalid):
                    beats.append(((yield dut.m_axis_tkeep), (yield dut.m_axis_tlast)))
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data)
            yield dut.s_axis_tkeep.eq(0xFFFF)
            yield dut.s_axis_tuser.eq(0)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0], (0xF, 0))
        self.assertEqual(beats[1], (0x1, 1))

    def _run_128_stream(self, tlps, ready=lambda cycle: 1, cycles=64):
        """Feeds whole TLPs (lists of 128-bit beats) to a 128-bit adapter; returns its output beats."""
        dut = SAxisRQAdapter(128)
        beats = []
        stream = [(beat, i == len(tlp) - 1) for tlp in tlps for i, beat in enumerate(tlp)]

        @passive
        def monitor():
            cycle = 0
            while True:
                if (yield dut.m_axis_tvalid) and (yield dut.m_axis_tready):
                    beats.append(((yield dut.m_axis_tdata), (yield dut.m_axis_tkeep), (yield dut.m_axis_tlast)))
                yield dut.m_axis_tready.eq(ready(cycle))
                cycle += 1
                yield

        def stim():
            yield
            for beat, last in stream:
                yield dut.s_axis_tvalid.eq(1)
                yield dut.s_axis_tdata.eq(beat)
                yield dut.s_axis_tlast.eq(last)
                yield dut.s_axis_tkeep.eq(0xFFFF)
                yield
                while not (yield dut.s_axis_tready):
                    yield
            yield dut.s_axis_tvalid.eq(0)
            for _ in range(cycles):
                yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        return beats

    @staticmethod
    def _128_tlp(write, is_4dw, addr, payload, tag=0x5a):
        fmt = (0b010 if write else 0b000) | int(is_4dw)
        dwlen = len(payload) if write else 4
        dw0 = dwlen | (fmt << 29)
        dw1 = 0xFF | (tag << 8) | (0xBEEF << 16)
        dws = [dw0, dw1] + ([addr >> 32, addr & 0xFFFFFFFF] if is_4dw else [addr & 0xFFFFFFFF])
        dws += payload
        dws += [0] * (-len(dws) % 4)
        return [sum(dws[i + k] << (32*k) for k in range(4)) for i in range(0, len(dws), 4)]

    def test_128_4dw_read(self):
        addr = 0x10_1234_5670
        tlp = self._128_tlp(False, True, addr, [])
        beats = self._run_128_stream([tlp])
        self.assertEqual(len(beats), 1)
        out_data, out_keep, out_last = beats[0]
        self.assertEqual(out_data & ((1 << 64) - 1), addr)
        self.assertEqual(out_data >> 64, _rq_header(tlp[0], 0))
        self.assertEqual((out_keep, out_last), (0xF, 1))

    def test_128_4dw_write_unshifted(self):
        for ndw in [1, 4, 5, 9]:
            with self.subTest(ndw=ndw):
                addr = 0x10_8000_0000 | (ndw << 4)
                payload = [0xA0000000 | i for i in range(ndw)]
                tlp = self._128_tlp(True, True, addr, payload)
                beats = self._run_128_stream([tlp], ready=lambda c: c % 3 != 1)
                self.assertEqual(len(beats), 1 + (ndw + 3) // 4)  # no extra beat
                self.assertEqual(beats[0][0] & ((1 << 64) - 1), addr)
                self.assertEqual(beats[0][0] >> 64, _rq_header(tlp[0], 0))
                self.assertEqual(beats[0][2], 0)
                got = [b[0] >> (32*k) & 0xFFFFFFFF for b in beats[1:] for k in range(4)]
                self.assertEqual(got[:ndw], payload)
                self.assertEqual([b[2] for b in beats[1:]], [0] * ((ndw + 3) // 4 - 1) + [1])

    def test_128_mixed_sequence(self):
        """3DW and 4DW reads and writes back to back under backpressure, including a 3DW write's
        extra beat followed by another request."""
        reqs = [(True, False, 5), (False, True, 0), (True, True, 5), (True, False, 1),
                (False, False, 0), (True, True, 1), (True, False, 9), (False, True, 0)]
        tlps, expect = [], []
        for n, (write, is_4dw, ndw) in enumerate(reqs):
            addr = (0x10_0000_0000 if is_4dw else 0) | (0x1000 * (n + 1))
            payload = [0xD0000000 | (n << 8) | i for i in range(ndw)]
            tlp = self._128_tlp(write, is_4dw, addr, payload, tag=n)
            tlps.append(tlp)
            expect.append((tlp, addr, payload))
        for ready in [lambda c: 1, lambda c: c % 3 != 1, lambda c: c % 4 == 0]:
            beats = self._run_128_stream(tlps, ready=ready, cycles=128)
            k = 0
            for tlp, addr, payload in expect:
                self.assertEqual(beats[k][0] & ((1 << 64) - 1), addr)
                self.assertEqual(beats[k][0] >> 64, _rq_header(tlp[0], 0))
                k += 1
                got = []
                while len(got) < len(payload):
                    got += [beats[k][0] >> (32*j) & 0xFFFFFFFF for j in range(4)]
                    k += 1
                self.assertEqual(got[:len(payload)], payload)
                self.assertEqual(beats[k - 1][2], 1)
            self.assertEqual(k, len(beats))

    def test_256_first_beat_rewrite(self):
        for is_4dw in [False, True]:
            with self.subTest(is_4dw=is_4dw):
                dut = SAxisRQAdapter(256)
                data = int("112233445566778899aabbccddeeff00" * 2, 16)
                data &= ~0x3FF
                data &= ~(1 << 29)
                data |= 0x055
                data |= int(is_4dw) << 29
                tuser = 0b1000
                tkeep = (1 << 32) - 1

                beats = []

                @passive
                def monitor():
                    for _ in range(6):
                        if (yield dut.m_axis_tvalid):
                            beats.append(((yield dut.m_axis_tdata), (yield dut.m_axis_tkeep), (yield dut.m_axis_tlast), (yield dut.m_axis_tuser)))
                        yield

                def stim():
                    yield dut.m_axis_tready.eq(1)
                    yield
                    yield dut.s_axis_tvalid.eq(1)
                    yield dut.s_axis_tlast.eq(1)
                    yield dut.s_axis_tdata.eq(data)
                    yield dut.s_axis_tkeep.eq(tkeep)
                    yield dut.s_axis_tuser.eq(tuser)
                    yield
                    yield dut.s_axis_tvalid.eq(0)
                    yield

                run_simulation(dut, [stim(), monitor()], vcd_name=None)
                self.assertEqual(len(beats), 1)
                out_data, out_keep, out_last, out_user = beats[0]
                self.assertEqual(out_data, _rq_256_first_beat_data(data, tuser))
                self.assertEqual(out_keep, _rq_256_first_beat_keep(data, tkeep))
                self.assertEqual(out_last, 1)
                self.assertEqual(out_user & 0xFF, (((data >> 36) & 0xF) << 4) | ((data >> 32) & 0xF))

    def test_512_first_beat_rewrite(self):
        for is_4dw in [False, True]:
            with self.subTest(is_4dw=is_4dw):
                dut = SAxisRQAdapter(512)
                data = int("00112233445566778899aabbccddeeff" * 4, 16)
                data &= ~(0x3 << 30)  # read
                data &= ~0x3FF
                data |= 0x005         # < 13, should end on first beat
                data &= ~(1 << 29)
                data |= int(is_4dw) << 29
                tuser = 0b1000
                tkeep = (1 << 64) - 1

                beats = []

                @passive
                def monitor():
                    for _ in range(8):
                        if (yield dut.m_axis_tvalid):
                            beats.append(((yield dut.m_axis_tdata), (yield dut.m_axis_tkeep), (yield dut.m_axis_tlast), (yield dut.m_axis_tuser)))
                        yield

                def stim():
                    yield dut.m_axis_tready.eq(1)
                    yield
                    yield dut.s_axis_tvalid.eq(1)
                    yield dut.s_axis_tlast.eq(1)
                    yield dut.s_axis_tdata.eq(data)
                    yield dut.s_axis_tkeep.eq(tkeep)
                    yield dut.s_axis_tuser.eq(tuser)
                    yield
                    yield dut.s_axis_tvalid.eq(0)
                    yield

                run_simulation(dut, [stim(), monitor()], vcd_name=None)
                self.assertEqual(len(beats), 1)
                out_data, out_keep, out_last, out_user = beats[0]
                self.assertEqual(out_data, _rq_512_first_beat_data(data, tuser))
                self.assertEqual(out_keep, _rq_512_first_beat_keep(data, tkeep))
                self.assertEqual(out_last, 1)
                self.assertEqual((out_user >> 36) & 0x1, 1)

    def test_256_be_latched_on_second_beat(self):
        dut = SAxisRQAdapter(256)
        data0 = int("00112233445566778899aabbccddeeff" * 2, 16)
        data1 = int("ffeeddccbbaa99887766554433221100" * 2, 16)

        # First beat BE values that must be reused on second beat.
        data0 &= ~((0xFF) << 32)
        data0 |= (0xA << 36) | (0x5 << 32)

        beats = []

        @passive
        def monitor():
            for _ in range(8):
                if (yield dut.m_axis_tvalid):
                    beats.append((yield dut.m_axis_tuser) & 0xFF)
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(0)
            yield dut.s_axis_tdata.eq(data0)
            yield dut.s_axis_tkeep.eq((1 << 32) - 1)
            yield dut.s_axis_tuser.eq(0)
            yield
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data1)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0], 0xA5)
        self.assertEqual(beats[1], 0xA5)

    def test_512_write_dwlen_13_delayed_last(self):
        dut = SAxisRQAdapter(512)
        data = int("89abcdef01234567fedcba9876543210" * 4, 16)
        data |= (0x1 << 30)      # write
        data &= ~(1 << 29)       # 3DW
        data &= ~0x3FF
        data |= 13               # dwlen == 13 triggers delayed-last path

        beats = []

        @passive
        def monitor():
            for _ in range(10):
                if (yield dut.m_axis_tvalid):
                    beats.append(((yield dut.m_axis_tkeep), (yield dut.m_axis_tlast)))
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data)
            yield dut.s_axis_tkeep.eq((1 << 64) - 1)
            yield dut.s_axis_tuser.eq(0)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0], (0xFFFF, 0))
        self.assertEqual(beats[1], (0x0001, 1))

    def test_512_write_4dw_multi_beat(self):
        dut = SAxisRQAdapter(512)
        data0 = int("00112233445566778899aabbccddeeff" * 4, 16)
        data1 = int("ffeeddccbbaa99887766554433221100" * 4, 16)
        data0 &= ~(0x3 << 30)
        data0 |= (0x1 << 30)     # write
        data0 |= (1 << 29)       # 4DW
        data0 &= ~0x3FF
        data0 |= 32
        keep0 = (1 << 64) - 1
        keep1 = 0x0000ffff0000ffff
        tuser = 0b1000

        beats = []

        @passive
        def monitor():
            for _ in range(16):
                if (yield dut.m_axis_tvalid):
                    beats.append((
                        (yield dut.m_axis_tdata),
                        (yield dut.m_axis_tkeep),
                        (yield dut.m_axis_tlast),
                        (yield dut.m_axis_tuser),
                    ))
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            yield dut.s_axis_tvalid.eq(1)
            yield dut.s_axis_tlast.eq(0)
            yield dut.s_axis_tdata.eq(data0)
            yield dut.s_axis_tkeep.eq(keep0)
            yield dut.s_axis_tuser.eq(tuser)
            yield
            yield dut.s_axis_tlast.eq(1)
            yield dut.s_axis_tdata.eq(data1)
            yield dut.s_axis_tkeep.eq(keep1)
            yield
            yield dut.s_axis_tvalid.eq(0)
            yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0][0], _rq_512_first_beat_data(data0, tuser))
        self.assertEqual(beats[0][1], _rq_512_first_beat_keep(data0, keep0))
        self.assertEqual(beats[0][2], 0)
        self.assertEqual(beats[1][0], data1)
        self.assertEqual(beats[1][1], _rq_512_keep_or(keep1))
        self.assertEqual(beats[1][2], 1)

    def test_256_backpressure_equivalence(self):
        beat0 = int("00112233445566778899aabbccddeeff" * 2, 16)
        beat1 = int("ffeeddccbbaa99887766554433221100" * 2, 16)
        beat0 &= ~0x3FF
        beat0 |= 0x055

        in_beats = [
            dict(data=beat0, keep=(1 << 32) - 1, user=0, last=0),
            dict(data=beat1, keep=(1 << 32) - 1, user=0, last=1),
        ]

        def run(ready_pattern):
            dut = SAxisRQAdapter(256)
            out_beats = []

            @passive
            def monitor():
                while len(out_beats) < 2:
                    if (yield dut.m_axis_tvalid) and (yield dut.m_axis_tready):
                        out_beats.append((
                            (yield dut.m_axis_tdata),
                            (yield dut.m_axis_tkeep),
                            (yield dut.m_axis_tlast),
                            (yield dut.m_axis_tuser),
                        ))
                    yield

            def stim():
                yield dut.s_axis_tvalid.eq(0)
                yield
                cyc = 0
                i = 0
                while i < len(in_beats):
                    yield dut.m_axis_tready.eq(1 if ready_pattern[cyc % len(ready_pattern)] else 0)
                    beat = in_beats[i]
                    yield dut.s_axis_tvalid.eq(1)
                    yield dut.s_axis_tdata.eq(beat["data"])
                    yield dut.s_axis_tkeep.eq(beat["keep"])
                    yield dut.s_axis_tuser.eq(beat["user"])
                    yield dut.s_axis_tlast.eq(beat["last"])
                    if (yield dut.s_axis_tready):
                        i += 1
                    cyc += 1
                    yield
                yield dut.s_axis_tvalid.eq(0)
                for _ in range(24):
                    yield dut.m_axis_tready.eq(1 if ready_pattern[cyc % len(ready_pattern)] else 0)
                    cyc += 1
                    yield

            run_simulation(dut, [stim(), monitor()], vcd_name=None)
            return out_beats

        ready_all_ones = [1] * 128
        ready_bursty = [1 if ((i * 19 + 7) % 10) not in [0, 1, 2, 3] else 0 for i in range(128)]
        self.assertEqual(run(ready_bursty), run(ready_all_ones))

    def test_512_multi_packet_continuity_dwlen_thresholds(self):
        dut = SAxisRQAdapter(512)

        def make_first_beat(dwlen, is_write, be_code):
            d = int("0123456789abcdeffedcba9876543210" * 4, 16)
            # Req type class bits.
            d &= ~(0x3 << 30)
            if is_write:
                d |= (0x1 << 30)
            d &= ~(1 << 29)  # 3DW
            # DLen.
            d &= ~0x3FF
            d |= dwlen & 0x3FF
            # Distinct BE nibble pair.
            d &= ~((0xFF) << 32)
            d |= ((be_code & 0xF) << 36) | (((be_code + 1) & 0xF) << 32)
            return d

        beat_stream = [
            # Packet A: write dwlen=1 (single output beat, last=1).
            dict(data=make_first_beat(1,  True, 0x1), last=1),
            # Packet B: write dwlen=13 (delayed-last: two output beats).
            dict(data=make_first_beat(13, True, 0x2), last=1),
            # Packet C: read dwlen=14 (single output beat, last=1).
            dict(data=make_first_beat(14, False, 0x3), last=1),
            # Packet D: read dwlen=0 (single output beat, last=1).
            dict(data=make_first_beat(0,  False, 0x4), last=1),
        ]

        out_beats = []

        @passive
        def monitor():
            for _ in range(64):
                if (yield dut.m_axis_tvalid) and (yield dut.m_axis_tready):
                    out_beats.append({
                        "data": (yield dut.m_axis_tdata),
                        "last": (yield dut.m_axis_tlast),
                        "user": (yield dut.m_axis_tuser),
                    })
                yield

        def stim():
            yield dut.m_axis_tready.eq(1)
            yield
            i = 0
            # Keep valid asserted while feeding consecutive packets.
            while i < len(beat_stream):
                beat = beat_stream[i]
                yield dut.s_axis_tvalid.eq(1)
                yield dut.s_axis_tdata.eq(beat["data"])
                yield dut.s_axis_tkeep.eq((1 << 64) - 1)
                yield dut.s_axis_tuser.eq(0)
                yield dut.s_axis_tlast.eq(beat["last"])
                if (yield dut.s_axis_tready):
                    i += 1
                yield
            yield dut.s_axis_tvalid.eq(0)
            for _ in range(24):
                yield

        run_simulation(dut, [stim(), monitor()], vcd_name=None)

        # Expected output beat boundaries across A/B/C/D with no-idle packet transition.
        # A: 1 beat, B: 2 beats (delayed last), C: 1 beat, D: 1 beat.
        self.assertEqual(len(out_beats), 5)
        self.assertEqual([b["last"] for b in out_beats], [1, 0, 1, 1, 1])

        # Check SOP boundaries on threshold packets via header dwlen.
        first_indices = [0, 1, 3, 4]
        dlen_seen = [((out_beats[i]["data"] >> 64) & 0x3FF) for i in first_indices[:2]]
        self.assertEqual(dlen_seen, [1, 13])

    def test_poison_ecrc_matrix_all_widths(self):
        for data_width in [128, 256, 512]:
            header_lsb = 64
            for poison_data in [0, 1]:
                for poison_user in [0, 1]:
                    for ecrc_data in [0, 1]:
                        for ecrc_user in [0, 1]:
                            out_data = self._run_poison_ecrc_matrix_case(
                                data_width=data_width,
                                poison_data=poison_data,
                                poison_user=poison_user,
                                ecrc_data=ecrc_data,
                                ecrc_user=ecrc_user,
                            )
                            expected_poison = poison_data | poison_user
                            expected_ecrc = ecrc_data | ecrc_user
                            self.assertEqual((out_data >> (header_lsb + 15)) & 0x1, expected_poison)
                            self.assertEqual((out_data >> (header_lsb + 63)) & 0x1, expected_ecrc)

    def test_keep_be_fuzz_all_widths(self):
        rng = random.Random(0x5A1700)

        def expected_keep(width, data, keep):
            if width == 128:
                return 0xF
            if width == 256:
                return _rq_256_first_beat_keep(data, keep)
            return _rq_512_first_beat_keep(data, keep)

        for data_width in [128, 256, 512]:
            keep_width = data_width // 8
            for _ in range(40):
                dut = SAxisRQAdapter(data_width)
                beats = []

                firstbe = rng.getrandbits(4)
                lastbe = rng.getrandbits(4)

                data = rng.getrandbits(data_width)
                data &= ~(0xFF << 32)
                data |= (firstbe << 32) | (lastbe << 36)
                data &= ~(0x3 << 30)  # read request to force single output beat
                data &= ~0x3FF
                data |= 1
                keep = rng.getrandbits(keep_width)
                tuser = rng.getrandbits(4)

                @passive
                def monitor():
                    for _ in range(8):
                        if (yield dut.m_axis_tvalid):
                            beats.append({
                                "keep": (yield dut.m_axis_tkeep),
                                "user": (yield dut.m_axis_tuser),
                                "last": (yield dut.m_axis_tlast),
                            })
                        yield

                def stim():
                    yield dut.m_axis_tready.eq(1)
                    yield
                    yield dut.s_axis_tvalid.eq(1)
                    yield dut.s_axis_tlast.eq(1)
                    yield dut.s_axis_tdata.eq(data)
                    yield dut.s_axis_tkeep.eq(keep)
                    yield dut.s_axis_tuser.eq(tuser)
                    yield
                    yield dut.s_axis_tvalid.eq(0)
                    yield

                run_simulation(dut, [stim(), monitor()], vcd_name=None)
                self.assertEqual(len(beats), 1)
                self.assertEqual(beats[0]["last"], 1)
                self.assertEqual(beats[0]["keep"], expected_keep(data_width, data, keep))
                if data_width in [128, 256]:
                    self.assertEqual(beats[0]["user"] & 0xFF, (lastbe << 4) | firstbe)
                else:
                    self.assertEqual(beats[0]["user"] & 0xF, firstbe)
                    self.assertEqual((beats[0]["user"] >> 8) & 0xF, lastbe)
