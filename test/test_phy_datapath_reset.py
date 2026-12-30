#
# This file is part of LitePCIe.
#
# Copyright (c) 2026 Olivier Hault
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from litex.gen.sim import run_simulation
from litex.soc.interconnect.stream import ClockDomainCrossing

from litepcie.phy.common import PHYRXDatapath, PHYTXDatapath

# Test PHY Datapath Reset --------------------------------------------------------------------------

class TestPHYDatapathReset(unittest.TestCase):
    """The PCIe domain is reset with the link (PERST#, hot reset, link down) while the core keeps
    running, and the core can be reset while the link is up: the side that is not in reset must not
    receive data from before the reset."""
    def reset_test(self, datapath_cls, cd_sink, cd_source, beats):
        class DUT(Module):
            def __init__(self):
                self.clock_domains.cd_core = ClockDomain("core")
                self.clock_domains.cd_pcie = ClockDomain("pcie")
                self.submodules.datapath = datapath_cls(64, 64, "core")

        dut          = DUT()
        sink, source = dut.datapath.sink, dut.datapath.source
        cdc, = [m for _, m in dut.datapath._submodules if isinstance(m, ClockDomainCrossing)]
        received     = []

        def send(data):
            yield sink.valid.eq(1)
            yield sink.dat.eq(data)
            yield
            while (yield sink.ready) == 0:
                yield
            yield sink.valid.eq(0)

        def generator():
            for n in range(beats):
                yield from send(n)
            for _ in range(20):
                yield
            # Reset of the producer side only.
            rst = getattr(dut, f"cd_{cd_sink}").rst
            yield rst.eq(1)
            for _ in range(10):
                yield
            yield rst.eq(0)
            for _ in range(10):
                yield
            yield from send(0xcafe)

        def checker():
            yield source.ready.eq(1)
            for _ in range(150):
                yield
                if (yield source.valid):
                    received.append((yield source.dat))

        periods = {"core": 8, "pcie": 10}
        clocks  = {**periods, f"from{cdc.duid}": periods[cd_sink], f"to{cdc.duid}": periods[cd_source]}
        run_simulation(dut, {cd_sink: [generator()], cd_source: [checker()]}, clocks)
        self.assertEqual(received, list(range(beats)) + [0xcafe])

    def test_rx_link_reset(self):
        for beats in [1, 3, 21, 32]:
            with self.subTest(beats=beats):
                self.reset_test(PHYRXDatapath, "pcie", "core", beats)

    def test_tx_core_reset(self):
        for beats in [1, 3, 21, 32]:
            with self.subTest(beats=beats):
                self.reset_test(PHYTXDatapath, "core", "pcie", beats)

if __name__ == "__main__":
    unittest.main()
