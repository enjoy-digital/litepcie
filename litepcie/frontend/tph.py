#
# This file is part of LitePCIe.
#
# SPDX-License-Identifier: BSD-2-Clause

from migen import *

from litex.gen import *

# TPH Requester Extended Capability ----------------------------------------------------------------

class LitePCIeTPHCapability(LiteXModule):
    """Basic Device Specific mode with one Steering Tag for a DMA writer."""
    def __init__(self, request, completion, completer_id, base):
        self.enable       = Signal()
        self.steering_tag = Signal(8)

        # # #

        address   = Cat(request.register_no, request.ext_reg)
        mode      = Signal(3)
        requester = Signal(2)
        self.comb += self.enable.eq((mode == 2) & (requester == 1))

        # Latch one response so the configuration TLP can drain even if TX stalls.
        self.comb += [
            request.ready.eq(~completion.valid),
            completion.first.eq(1),
            completion.last.eq(1),
            completion.end.eq(1),
            completion.byte_count.eq(4),
            completion.cmp_id.eq(completer_id),
        ]
        self.sync += [
            If(completion.ready, completion.valid.eq(0)),
            If(request.valid & request.ready,
                completion.valid.eq(1),
                completion.req_id.eq(request.req_id),
                completion.tag.eq(request.tag),
                completion.tc.eq(request.tc),
                completion.no_data.eq(request.we),
                completion.len.eq(Mux(request.we, 0, 1)),
                completion.dat.eq(0),
                If(request.func == 0,
                    If(request.we,
                        If(address == base + 2,
                            If(request.first_be[0], mode.eq(request.dat[:3])),
                            If(request.first_be[1], requester.eq(request.dat[8:10])),
                        ),
                        If((address == base + 3) & request.first_be[0],
                            self.steering_tag.eq(request.dat[:8]),
                        ),
                    ).Else(
                        Case(address, {
                            base:     completion.dat.eq(0x00010017), # TPH v1, end of list.
                            base + 1: completion.dat.eq(0x00000204), # Device Specific, one ST in capability.
                            base + 2: completion.dat.eq(mode | (requester << 8)),
                            base + 3: completion.dat.eq(self.steering_tag),
                        })
                    )
                )
            )
        ]
