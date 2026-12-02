#
# This file is part of LitePCIe.
#
# SPDX-License-Identifier: BSD-2-Clause

import unittest
from types import SimpleNamespace

from migen import *
from migen.sim import run_simulation

from litex.soc.interconnect import stream

from litepcie.common import phy_layout
from litepcie.core.endpoint import LitePCIeEndpoint


class TestTPHCapability(unittest.TestCase):
    def test_configuration_tlps(self):
        phy = SimpleNamespace(data_width=64, id=0x0300, with_tph=True, ext_cfg_base=0x6b, tph_reset=Signal(),
            source=stream.Endpoint(phy_layout(64)), sink=stream.Endpoint(phy_layout(64)))
        dut = LitePCIeEndpoint(phy)

        def access(address, value=None, be=0xf):
            write = value is not None
            # 7-Series AXI uses PCIe header DWORDs and byte-swapped payload DWORDs.
            header = ((0x44 if write else 0x04) << 24) | 1
            yield phy.source.valid.eq(1)
            yield phy.source.first.eq(1)
            yield phy.source.last.eq(0)
            yield phy.source.be.eq(0xff)
            yield phy.source.dat.eq(header | ((0x01235a00 | be) << 32))
            yield
            while not (yield phy.source.ready):
                yield
            payload = int.from_bytes((value or 0).to_bytes(4, "little"), "big")
            yield phy.source.first.eq(0)
            yield phy.source.last.eq(1)
            yield phy.source.be.eq(0xff if write else 0x0f)
            yield phy.source.dat.eq((0x03000000 | address) | (payload << 32))
            yield
            while not (yield phy.source.ready):
                yield
            yield phy.source.valid.eq(0)

            # Hold the reply stalled, then check every DWORD including its valid bytes.
            yield phy.sink.ready.eq(0)
            for _ in range(8):
                yield
            yield phy.sink.ready.eq(1)
            words = []
            for _ in range(24):
                yield
                if (yield phy.sink.valid):
                    for lane in range(2):
                        if ((yield phy.sink.be) >> (4*lane)) & 0xf:
                            words.append(((yield phy.sink.dat) >> (32*lane)) & 0xffffffff)
                    if (yield phy.sink.last):
                        break
            self.assertEqual(words[:3], [0x0a000000 if write else 0x4a000001,
                                          0x03000004, 0x01235a00])
            self.assertEqual(len(words), 3 if write else 4)
            if not write:
                return int.from_bytes(words[3].to_bytes(4, "big"), "little")

        def stimulus():
            self.assertEqual((yield from access(0x1ac)), 0x00010017)
            self.assertEqual((yield from access(0x1b0)), 0x00000204)
            yield from access(0x1ac, 0xffffffff)
            self.assertEqual((yield from access(0x9ac)), 0)
            yield from access(0x1b8, 0xab5a)
            yield from access(0x1b8, 0xff00, be=2)
            yield from access(0x9b8, 0xcc)
            self.assertEqual((yield from access(0x1b8)), 0x5a)
            self.assertEqual((yield dut.tph.enable), 0)
            yield from access(0x1b4, 2, be=1)
            yield from access(0x1b4, 0x100, be=2)
            self.assertEqual((yield from access(0x1b4)), 0x102)
            self.assertEqual((yield dut.tph.enable), 1)
            self.assertEqual((yield dut.tph.steering_tag), 0x5a)
            yield from access(0x1b4, 0x300, be=2)
            self.assertEqual((yield dut.tph.enable), 0)
            yield phy.tph_reset.eq(1)
            yield
            yield phy.tph_reset.eq(0)
            self.assertEqual((yield from access(0x1b4)), 0)
            self.assertEqual((yield from access(0x1b8)), 0)

        run_simulation(dut, stimulus())
