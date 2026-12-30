#
# This file is part of LitePCIe.
#
# Copyright (c) 2026 Dirk Eibach
# SPDX-License-Identifier: BSD-2-Clause

import random
import unittest

from migen import *

from litepcie.phy.soft.tl.adapter import ECRCStripper

def tlp(fmt, length, td, seed):
    """DWs of a TLP (byte 0 on bits 7:0), followed by its Digest with td."""
    prng = random.Random(seed)
    dw0  = (fmt << 5) | (td << 23) | (((length >> 8) & 0x3) << 16) | ((length & 0xff) << 24)
    n    = (4 if fmt & 1 else 3) + ((length or 1024) if fmt & 2 else 0)
    dws  = [dw0] + [prng.getrandbits(32) for _ in range(n - 1)]
    want = [dw0 & ~(1 << 23)] + dws[1:]
    if td:
        dws.append(prng.getrandbits(32))
    return dws, want

class TestSoftECRCStripper(unittest.TestCase):
    def run_stripper(self, ndw, tlps):
        dut      = ECRCStripper(ndw)
        received = []

        def driver():
            prng = random.Random(1)
            for dws, _ in tlps:
                for i in range(0, len(dws), ndw):
                    beat = dws[i:i + ndw]
                    while prng.randrange(4) == 0:
                        yield dut.sink.valid.eq(0)
                        yield
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.last.eq(i + ndw >= len(dws))
                    yield dut.sink.data.eq(sum(dw << 32*j for j, dw in enumerate(beat)))
                    if ndw > 1:
                        yield dut.sink.dws.eq(len(beat))
                    yield
                    while not (yield dut.sink.ready):
                        yield
            yield dut.sink.valid.eq(0)
            for _ in range(16):
                yield

        @passive
        def monitor():
            prng = random.Random(2)
            dws  = []
            while True:
                yield dut.source.ready.eq(prng.randrange(3) != 0)
                yield
                if (yield dut.source.valid) and (yield dut.source.ready):
                    data  = (yield dut.source.data)
                    count = (yield dut.source.dws) if ndw > 1 else 1
                    dws  += [(data >> 32*j) & 0xffffffff for j in range(count)]
                    if (yield dut.source.last):
                        received.append(dws)
                        dws = []

        run_simulation(dut, [driver(), monitor()])
        self.assertEqual(received, [want for _, want in tlps])

    def check(self, ndw):
        tlps = []
        for n, (fmt, length, td) in enumerate((fmt, length, td)
            for fmt    in range(4)          # 3/4 DW header, with/without data.
            for length in [1, 2, 3, 4, 5, 8, 33]
            for td     in [0, 1]):
            tlps.append(tlp(fmt, length, td, n))
        random.Random(3).shuffle(tlps)
        tlps.append(tlp(2, 0, 1, 1000)) # 1024 DWs.
        tlps.append(tlp(0, 1, 0, 1001))
        self.run_stripper(ndw, tlps)

    def test_ndw1(self):
        self.check(1)

    def test_ndw2(self):
        self.check(2)

    def test_ndw4(self):
        self.check(4)

    def test_ndw8(self):
        self.check(8)

if __name__ == "__main__":
    unittest.main()
