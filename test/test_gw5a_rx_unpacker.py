#
# This file is part of LitePCIe.
#
# SPDX-License-Identifier: BSD-2-Clause

import random
import unittest

from migen import *

from litepcie.phy.gw5apciephy import GW5ARXUnpacker

# Helpers ------------------------------------------------------------------------------------------

def tlps_to_beats(tlps, straddle=True):
    """Pack TLPs (lists of DWs) in 8-DW beats as the Gowin hard IP does: a TLP starts at DW0 or,
    when the previous one ended in the lower half, at DW4 of the same beat."""
    beats = []
    cur   = None
    for tlp in tlps:
        start = 0
        # A single eop per beat: only a TLP that continues to the next beat can start at DW4.
        if straddle and cur is not None and len(cur["dws"]) <= 4 and not cur["sop"] and not cur.get("tail_used") and len(tlp) > 4:
            start = 4
        else:
            if cur is not None:
                beats.append(cur)
            cur = {"dws": [], "valid": [], "sop": False, "eop": False}
        if start == 4:
            while len(cur["dws"]) < 4:
                cur["dws"].append(0xdeadbeef); cur["valid"].append(0)
        first = True
        for i, dw in enumerate(tlp):
            if len(cur["dws"]) == 8:
                beats.append(cur)
                cur = {"dws": [], "valid": [], "sop": False, "eop": False}
            if first:
                cur["sop"] = True
                first = False
            cur["dws"].append(dw); cur["valid"].append(1)
        cur["eop"] = True
        if start == 4:
            cur["tail_used"] = True
    beats.append(cur)
    out = []
    for b in beats:
        dws   = b["dws"]   + [0xdeadbeef]*(8 - len(b["dws"]))
        valid = b["valid"] + [0]*(8 - len(b["valid"]))
        out.append((dws, valid, int(b["sop"]), int(b["eop"])))
    return out

def run(tlps, straddle, ready_prob=1.0, valid_prob=1.0, seed=0):
    random.seed(seed)
    dut   = GW5ARXUnpacker()
    beats = tlps_to_beats(tlps, straddle)
    words = []

    def gen_sink():
        for dws, valid, sop, eop in beats:
            while random.random() > valid_prob:
                yield dut.sink.valid.eq(0)
                yield
            dat = 0
            be  = 0
            for i, (dw, v) in enumerate(zip(dws, valid)):
                dat |= dw << (32*i)
                be  |= (0xf if v else 0) << (4*i)
            yield dut.sink.valid.eq(1)
            yield dut.sink.dat.eq(dat)
            yield dut.sink.be.eq(be)
            yield dut.sink.first.eq(sop)
            yield dut.sink.last.eq(eop)
            yield
            while not (yield dut.sink.ready):
                yield
        yield dut.sink.valid.eq(0)

    def gen_source():
        for _ in range(2000):
            yield dut.source.ready.eq(int(random.random() < ready_prob))
            yield
            if (yield dut.source.valid) and (yield dut.source.ready):
                words.append(((yield dut.source.dat), (yield dut.source.be),
                    (yield dut.source.first), (yield dut.source.last)))

    run_simulation(dut, [gen_sink(), gen_source()])

    # Rebuild TLPs from first/last and the byte enables.
    out = []
    cur = None
    for dat, be, first, last in words:
        if first:
            assert cur is None, "first inside a TLP"
            cur = []
        assert cur is not None, "data outside a TLP"
        for i in range(2):
            if (be >> (4*i)) & 0xf:
                cur.append((dat >> (32*i)) & 0xffffffff)
        if last:
            out.append(cur)
            cur = None
    return out

def make_tlps(lengths, seed=1):
    random.seed(seed)
    return [[random.getrandbits(32) for _ in range(n)] for n in lengths]

# Test ---------------------------------------------------------------------------------------------

class TestGW5ARXUnpacker(unittest.TestCase):
    def test_cpld_then_straddled_cpld(self):
        # 128-byte CplD (3 + 32 DWs) ends at DW2 of its 5th beat: the next CplD starts at DW4.
        tlps = make_tlps([35, 35, 19])
        beats = tlps_to_beats(tlps, straddle=True)
        self.assertTrue(any(sop and eop and valid[4] for _, valid, sop, eop in beats))
        self.assertEqual(run(tlps, straddle=True), tlps)

    def test_short_tlps(self):
        tlps = make_tlps([3, 4, 3, 4, 3, 7, 3])
        self.assertEqual(run(tlps, straddle=True), tlps)

    def test_no_straddle(self):
        tlps = make_tlps([35, 3, 16, 8, 9])
        self.assertEqual(run(tlps, straddle=False), tlps)

    def test_random_backpressure(self):
        random.seed(5)
        lengths = [random.choice([3, 4, 5, 19, 35, 67, 8, 12]) for _ in range(30)]
        tlps = make_tlps(lengths, seed=7)
        for seed in range(4):
            self.assertEqual(run(tlps, straddle=True, ready_prob=0.6, valid_prob=0.7, seed=seed), tlps)

if __name__ == "__main__":
    unittest.main()
