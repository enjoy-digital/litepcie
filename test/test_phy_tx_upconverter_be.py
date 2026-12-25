import unittest

from migen import ClockDomain, Module
from migen.sim import passive, run_simulation
from litex.soc.interconnect.stream import ClockDomainCrossing
from litepcie.phy.common import PHYTXDatapath


class TestPHYTXUpConverterByteEnables(unittest.TestCase):
    def run_packets(self, core_width, pcie_width, packets):
        dut = Module()
        dut.clock_domains.cd_sys  = ClockDomain("sys")
        dut.clock_domains.cd_pcie = ClockDomain("pcie")
        dut.submodules.path = path = PHYTXDatapath(core_width, pcie_width, "sys")
        beats    = [beat for packet in packets for beat in packet]
        received = []

        def source():
            for data, be, first, last in beats:
                yield path.sink.dat.eq(data)
                yield path.sink.be.eq(be)
                yield path.sink.first.eq(first)
                yield path.sink.last.eq(last)
                yield path.sink.valid.eq(1)
                yield
                while not (yield path.sink.ready):
                    yield
            yield path.sink.valid.eq(0)
            for _ in range(200):
                yield

        @passive
        def monitor():
            yield path.source.ready.eq(1)
            while True:
                if (yield path.source.valid):
                    received.append(((yield path.source.dat), (yield path.source.be),
                                     (yield path.source.first), (yield path.source.last)))
                yield

        cdc = next(module for _, module in path._submodules
                   if isinstance(module, ClockDomainCrossing))
        clocks = {"sys": 13, "pcie": 8, f"from{cdc.duid}": 13, f"to{cdc.duid}": 8}
        run_simulation(dut, {"sys": source(), "pcie": monitor()}, clocks=clocks)
        return received

    def test_short_packet_after_full_word(self):
        # 64-bit core to the 256-bit Gowin TLP interface: a full word (e.g. the end of a DMA
        # write) then a 2-beat TLP (e.g. a 1-DW completion). The completion's unwritten slices
        # still hold the previous word's data, but their byte enables must be zero: the PHY
        # turns them into per-DW valids and the hard IP would send them as payload.
        full  = [(0x1000 + i, 0xff, int(i == 0), int(i == 3)) for i in range(4)]
        short = [(0x2000 + i, 0xff, int(i == 0), int(i == 1)) for i in range(2)]
        received = self.run_packets(64, 256, [full, short])
        self.assertEqual(len(received), 2)
        self.assertEqual(received[0][1], (1 << 32) - 1)
        data, be, first, last = received[1]
        self.assertEqual((first, last), (1, 1))
        self.assertEqual(be, 0xffff)
        self.assertEqual(data & ((1 << 128) - 1), (0x2001 << 64) | 0x2000)

    def test_partial_last_beat_keeps_its_byte_enables(self):
        full  = [(0x1000 + i, 0xff, int(i == 0), int(i == 3)) for i in range(4)]
        short = [(0x3000, 0xff, 1, 0), (0x3001, 0xff, 0, 0), (0x3002, 0x0f, 0, 1)]
        received = self.run_packets(64, 256, [full, short])
        self.assertEqual(received[1][1], 0x0fffff)


if __name__ == "__main__":
    unittest.main()
