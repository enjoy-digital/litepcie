#
# This file is part of LiteX.
#
# Copyright (c) 2024-2025 Enjoy-Digital <enjoy-digital.fr>
#
# SPDX-License-Identifier: BSD-2-Clause

import os
from shutil import which
import subprocess

from migen import *
from migen.fhdl.simplify import MemoryToArray
from migen.fhdl.decorators import ModuleTransformer
from migen.fhdl.specials import WRITE_FIRST
from migen.genlib.cdc import MultiReg

from litex.gen import *

from litex.soc.interconnect import axi
from litex.soc.interconnect.csr import *

from litepcie.common import *
from litepcie.phy.common import *

class GW5AFIFOStorage(ModuleTransformer):
    """Pipeline shallow FIFO writes and publish their pointer after commit.

    The original pointer reserves space immediately. Its CDC publication is
    delayed by one write edge to match the registered memory write grants.
    Each 32-bit bank has a preserved grant register to bound enable fanout,
    and a preserved read address register to bound read mux select fanout.
    """
    def transform_fragment(self, module, fragment):
        for memory in sorted(list(fragment.specials), key=lambda special: special.duid):
            if not isinstance(memory, Memory):
                continue
            writes = [port for port in memory.ports if port.we is not None]
            reads = [port for port in memory.ports if port.we is None]
            if not (memory.depth <= 16 and len(writes) == 1 and len(reads) == 1):
                raise ValueError("FIFO mapping requires a shallow simple dual-port memory")
            wr, rd = writes[0], reads[0]
            if wr.we_granularity or memory.init is not None or rd.mode != WRITE_FIRST:
                raise ValueError("Unsupported FIFO memory mode")
            publications = [special for special in fragment.specials
                if isinstance(special, MultiReg) and special.odomain == rd.clock.cd]
            if len(publications) != 1:
                raise ValueError("Expected exactly one FIFO write pointer synchronizer")
            publication = publications[0]
            committed = Signal.like(publication.i, name="committed_pointer")
            committed.attr.add("no_retiming")
            sync = fragment.sync.setdefault(wr.clock.cd, [])
            sync.append(committed.eq(publication.i))
            publication.i = committed
            data = Signal(memory.width, reset_less=True, name="write_data")
            sync.append(data.eq(wr.dat_w))
            storage = Array(Signal(memory.width, reset_less=True, name="fifo_word")
                            for _ in range(memory.depth))
            for word in range(memory.depth):
                for low in range(0, memory.width, 32):
                    high = min(low + 32, memory.width)
                    grant = Signal(name="write_grant")
                    grant.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
                    sync += [grant.eq(wr.we & (wr.adr == word)),
                             If(grant, storage[word][low:high].eq(data[low:high]))]
            for low in range(0, memory.width, 32):
                high = min(low + 32, memory.width)
                address = rd.adr
                if not rd.async_read:
                    address = Signal.like(rd.adr, name="read_address")
                    address.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
                    statement = address.eq(rd.adr)
                    if rd.re is not None:
                        statement = If(rd.re, statement)
                    fragment.sync.setdefault(rd.clock.cd, []).append(statement)
                bank = Array(word[low:high] for word in storage)
                fragment.comb.append(rd.dat_r[low:high].eq(bank[address]))
            fragment.specials.difference_update([memory, *memory.ports])


# GW5APCIEPHY --------------------------------------------------------------------------------------

class GW5APCIEPHY(LiteXModule):
    endianness = "big" # CHECKME.
    qword_aligned = False

    def __init__(self, platform, pads, nlanes=1, data_width=256, pcie_data_width=256, cd="sys",
        bar0_size=0x100000, with_config=False, ip_path=None,
        cdc_with_bram=True, cdc_depth=16, rx_timing_buffers=False, cdc_pipelined=False):
        # Streams ---------------------------------------------------------------------------------
        self.sink   = stream.Endpoint(phy_layout(data_width))
        self.source = stream.Endpoint(phy_layout(data_width))
        self.msi    = stream.Endpoint(msi_layout())

        # Registers --------------------------------------------------------------------------------
        self._link_status = CSRStatus(fields=[
            CSRField("status", size=1, values=[
                ("``0b0``", "Link Down."),
                ("``0b1``", "Link Up."),
            ]),
            CSRField("rate", size=1, values=[
                ("``0b0``", "2.5 Gb/s."),
                ("``0b1``", "5.0 Gb/s."),
            ]),
            CSRField("width", size=2, values=[
                ("``0b00``", "1-Lane link."),
                ("``0b01``", "2-Lane link."),
                ("``0b10``", "4-Lane link."),
                ("``0b11``", "8-Lane link."),
            ]),
            CSRField("ltssm", size=5, description="LTSSM State"),
        ])

        self._msi_enable  = CSRStatus(description="MSI Enable Status. ``1``: MSI is enabled.")
        self._msix_enable = CSRStatus(description="MSI-X Enable Status. ``1``: MSI-X is enabled.")

        self._tl_cfg_busdev    = CSRStatus(13,
            description="Bus Number and DeviceNumber information for PCIe devices.")
        self._tl_rx_bardec     = CSRStatus(6, description="Target BAR decoding.")
        self._tl_rx_err        = CSRStatus(8, description="Receive data error signal.")
        self._tl_tx_creditsp   = CSRStatus(32,
            description="Posted TLP controls the number of credits sent.")
        self._tl_tx_creditsnp  = CSRStatus(32,
            description="Non-Posted TLP controls the number of credits sent.")
        self._tl_tx_creditscpl = CSRStatus(32,
            description="Completion TLP controls the number of credits sent.")

        self.comb += [
            self._msi_enable.status.eq(1),
            self._msix_enable.status.eq(0),
        ]

        # Parameters/Locals ------------------------------------------------------------------------
        self.ip_path          = os.path.abspath(ip_path) if ip_path else None
        self.with_config      = with_config
        self.platform         = platform
        self.data_width       = data_width
        self.pcie_data_width  = pcie_data_width
        self.id               = Signal(16, reset_less=True)
        self.bar0_size        = bar0_size
        self.bar0_mask        = get_bar_mask(bar0_size)

        # FIXME: Decode the negotiated Device Control MPS/MRRS through the Gowin config/DRP path.
        self.max_request_size = Signal(16, reset=128)
        self.max_payload_size = Signal(16, reset=128)

        # # #

        self.nlanes = nlanes
        self.reset = Signal()

        assert nlanes in [1, 4]
        assert data_width in [64, 128, 256]
        assert pcie_data_width == 256

        self.comb += self.id.eq(Cat(
            Constant(0, 3),                  # Function number, single-function endpoint.
            self._tl_cfg_busdev.status[:5],  # Device number.
            self._tl_cfg_busdev.status[5:],  # Bus number.
        ))

        # Clocking / Reset -------------------------------------------------------------------------
        self.cd_pcie = ClockDomain()
        self.comb += [
            self.cd_pcie.clk.eq(ClockSignal("crg_pcie")),
            self.cd_pcie.rst.eq(~pads.rst_n | self.reset),
        ]

        if hasattr(pads, "wake_n"):
            self.comb += pads.wake_n.eq(0)

        # TX (FPGA --> HOST) CDC / Data Width Conversion -------------------------------------------
        tl_tx_ready      = Signal()
        tl_tx_data       = Signal(pcie_data_width)
        tl_tx_valid      = Signal(8)

        tx_datapath = PHYTXDatapath(
            core_data_width = data_width,
            pcie_data_width = pcie_data_width,
            clock_domain    = cd,
            cdc_depth       = cdc_depth,
            with_timing_buffers = cdc_pipelined)
        # The shallow CDC storage can use registers when BSRAM pulse-width
        # requirements are more restrictive than the fabric timing limits.
        self.tx_datapath = GW5AFIFOStorage()(tx_datapath) if cdc_pipelined else (
            tx_datapath if cdc_with_bram else MemoryToArray()(tx_datapath))
        s_axis_tx = self.tx_datapath.source
        self.comb += [
            self.sink.connect(self.tx_datapath.sink),
            s_axis_tx.ready.eq(~tl_tx_ready),
        ]
        for i in range(8):
            self.comb += tl_tx_valid[7-i].eq(Reduce("OR", s_axis_tx.be[i*4:(i+1)*4]) & s_axis_tx.valid)

        self.comb += self.swap_dwords(s_axis_tx.dat, tl_tx_data)

        # RX (HOST --> FPGA) CDC / Data Width Conversion -------------------------------------------
        tl_rx_data       = Signal(pcie_data_width)
        tl_rx_valid      = Signal(8)

        rx_datapath = PHYRXDatapath(
            core_data_width = data_width,
            pcie_data_width = pcie_data_width,
            clock_domain    = cd,
            cdc_depth       = cdc_depth,
            with_timing_buffers = rx_timing_buffers)
        self.rx_datapath = GW5AFIFOStorage()(rx_datapath) if cdc_pipelined else (
            rx_datapath if cdc_with_bram else MemoryToArray()(rx_datapath))
        m_axis_rx = self.rx_datapath.sink
        self.comb += [
            self.rx_datapath.source.connect(self.source),
            m_axis_rx.valid.eq(Reduce("OR", tl_rx_valid)), # FIXME: need something more clever
        ]
        for i in range(8):
            self.comb += m_axis_rx.be[i*4: (i+1)*4].eq(Replicate(tl_rx_valid[7-i], 4))

        self.comb += self.swap_dwords(tl_rx_data, m_axis_rx.dat)

        # MSI CDC (FPGA --> HOST) ------------------------------------------------------------------
        msi_int_status = Signal()
        msi_req        = Signal()
        msi_busy       = Signal()
        if cd == "pcie":
            cfg_msi = self.msi
        else:
            self.msi_cdc = msi_cdc = stream.ClockDomainCrossing(
                layout          = msi_layout(),
                cd_from         = cd,
                cd_to           = "pcie",
                with_common_rst = True,
            )
            self.comb += self.msi.connect(msi_cdc.sink)
            cfg_msi = msi_cdc.source

        # Pulse req once per MSI and wait for its ack: valid stays high when a second MSI is
        # already queued behind an acked one, so a rising edge of valid would miss it.
        self.comb += msi_int_status.eq(cfg_msi.valid)
        self.comb += msi_req.eq(cfg_msi.valid & ~msi_busy)
        self.sync.pcie += If(cfg_msi.ready,
            msi_busy.eq(0),
        ).Elif(msi_req,
            msi_busy.eq(1),
        )

        # PCIe hard IP -----------------------------------------------------------------------------

        self.ip_params = dict()
        self.ip_params.update(    
            # PCI Express Interface ----------------------------------------------------------------
            # Clk/Rst
            i_PCIE_Controller_Top_pcie_rstn_i             = ~ResetSignal("pcie"),
            i_PCIE_Controller_Top_pcie_tl_clk_i           = ClockSignal("pcie"),

            # Control
            o_PCIE_Controller_Top_pcie_linkup_o           = self.add_resync(self._link_status.fields.status, "sys"),
            o_PCIE_Controller_Top_pcie_ltssm_o            = self.add_resync(self._link_status.fields.ltssm,  "sys"),
            o_PCIE_Controller_Top_pcie_tl_cfg_busdev_o    = self.add_resync(self._tl_cfg_busdev.status,      "sys"),

            # TLP Receive Interface ----------------------------------------------------------------
            # TLP Receive Interface Ports
            i_PCIE_Controller_Top_pcie_tl_rx_wait_i       = ~m_axis_rx.ready,
            o_PCIE_Controller_Top_pcie_tl_rx_valid_o      = tl_rx_valid,
            o_PCIE_Controller_Top_pcie_tl_rx_bardec_o     = self.add_resync(self._tl_rx_bardec.status, "sys"),
            o_PCIE_Controller_Top_pcie_tl_rx_sop_o        = m_axis_rx.first,
            o_PCIE_Controller_Top_pcie_tl_rx_data_o       = tl_rx_data,
            o_PCIE_Controller_Top_pcie_tl_rx_eop_o        = m_axis_rx.last,
            i_PCIE_Controller_Top_pcie_tl_rx_masknp_i     = Constant(0, 1),
            o_PCIE_Controller_Top_pcie_tl_rx_err_o        = self.add_resync(self._tl_rx_err.status, "sys"),

            # TLP Transmit Interface ---------------------------------------------------------------
            # TLP Transmit Interface Ports
            i_PCIE_Controller_Top_pcie_tl_tx_valid_i      = tl_tx_valid,
            i_PCIE_Controller_Top_pcie_tl_tx_eop_i        = s_axis_tx.last,
            i_PCIE_Controller_Top_pcie_tl_tx_sop_i        = s_axis_tx.first, # CHECKME/FIXME: Verify it's generated by LitePCie.
            i_PCIE_Controller_Top_pcie_tl_tx_data_i       = tl_tx_data,
            o_PCIE_Controller_Top_pcie_tl_tx_wait_o       = tl_tx_ready,
            # TLP Transmit Credit Interface Ports
            o_PCIE_Controller_Top_pcie_tl_tx_creditsp_o   = self.add_resync(self._tl_tx_creditsp.status,   "sys"),
            o_PCIE_Controller_Top_pcie_tl_tx_creditsnp_o  = self.add_resync(self._tl_tx_creditsnp.status,  "sys"),
            o_PCIE_Controller_Top_pcie_tl_tx_creditscpl_o = self.add_resync(self._tl_tx_creditscpl.status, "sys"),

            # DRP ----------------------------------------------------------------------------------
            o_PCIE_Controller_Top_pcie_tl_drp_clk_o       = Open(),
            o_PCIE_Controller_Top_pcie_tl_drp_rddata_o    = Open(32),
            o_PCIE_Controller_Top_pcie_tl_drp_resp_o      = Open(),
            o_PCIE_Controller_Top_pcie_tl_drp_rd_valid_o  = Open(),
            o_PCIE_Controller_Top_pcie_tl_drp_ready_o     = Open(),
            i_PCIE_Controller_Top_pcie_tl_drp_addr_i      = Constant(0, 24),
            i_PCIE_Controller_Top_pcie_tl_drp_wrdata_i    = Constant(0, 32),
            i_PCIE_Controller_Top_pcie_tl_drp_strb_i      = Constant(0,  8),
            i_PCIE_Controller_Top_pcie_tl_drp_wr_i        = Constant(0,  1),
            i_PCIE_Controller_Top_pcie_tl_drp_rd_i        = Constant(0,  1),

            # MSI
            o_PCIE_Controller_Top_pcie_tl_int_ack_o       = cfg_msi.ready,
            i_PCIE_Controller_Top_pcie_tl_int_status_i    = msi_int_status,
            i_PCIE_Controller_Top_pcie_tl_int_req_i       = msi_req,
            i_PCIE_Controller_Top_pcie_tl_int_msinum_i    = cfg_msi.dat[:5],
        )

        if nlanes == 1:
            self.ip_params.update(
                # Unused/undocumented
                i_gpio_refclk3_i = Constant(0, 1),
                i_gpio_refclk2_i = Constant(0, 1),
                i_gpio_refclk1_i = Constant(0, 1),
                i_gpio_refclk0_i = Constant(0, 1),
            )

    # Data Ordering Helper -------------------------------------------------------------------------
    def swap_dwords(self, src, dst):
        assert len(src) == len(dst)
        ndwords = len(src)//32
        r = []
        for i in range(ndwords):
            r.append(dst[i*32:(i + 1)*32].eq(src[(ndwords - i - 1)*32:(ndwords - i - 0)*32]))
        return r

    # Resync Helper --------------------------------------------------------------------------------
    def add_resync(self, sig, clk="sys"):
        _sig = Signal.like(sig)
        self.specials += MultiReg(_sig, sig, clk)
        return _sig

    # Finalize -------------------------------------------------------------------------------------
    def do_finalize(self):
        src_dir = os.path.join(self.platform.output_dir, "gw5apciephy")
        src_zip = os.path.join(self.platform.output_dir, "gw5apciephy.zip")
        url     = "https://github.com/user-attachments/files/18846086/gw5apciephy.zip"
        if self.ip_path is None and not os.path.exists(src_dir):
            # If zip archive is not available
            if not os.path.exists(src_zip):
                # Download archive.
                # Build the wget command
                command = ["wget", "-O" , src_zip, url]
                try:
                    print(f"Downloading {url}...")
                    # Execute the wget command
                    result = subprocess.run(command, check=True)
                    print(f"Downloaded {src_zip} successfully!")
                except subprocess.CalledProcessError as e:
                    print(f"Failed to download {url}. Error: {e}")
                except FileNotFoundError:
                    print("The 'wget' command is not available. Please install wget and try again.")

            # Extract archive.
            # Build the wget command
            command = ["unzip", src_zip, "-d" , self.platform.output_dir]
            try:
                print(f"Unzipping {src_zip}...")
                # Execute the wget command
                result = subprocess.run(command, check=True)
                print(f"Unzipped {src_zip} successfully!")
            except subprocess.CalledProcessError as e:
                print(f"Failed to unzip {src_zip}. Error: {e}")
            except FileNotFoundError:
                print("The 'unzip' command is not available. Please install unzip and try again.")

        src_dir = self.ip_path or os.path.join(src_dir, f"gw5apciephyx{self.nlanes}")

        if self.with_config:
            from litepcie.phy.gw5apcieconfig import generate
            gowin_home = os.environ.get("GOWIN_HOME")
            if gowin_home is None:
                gw_sh = which("gw_sh")
                if gw_sh is None:
                    raise OSError("Set GOWIN_HOME or add gw_sh to PATH to generate PCIe configuration.")
                gowin_home = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(gw_sh))))
            csr_path = generate(gowin_home, os.path.join(src_dir, "gw5apciephy.ipc"),
                os.path.join(self.platform.output_dir, "gw5apciephy.csr"))
            self.platform.toolchain.additional_tcl_commands.append("set_csr {" + str(csr_path) + "}")

        self.platform.add_source(os.path.join(src_dir, "gw5apciephy.v"))
        self.platform.add_source(os.path.join(src_dir, "pcie_controller", "pcie_controller.v"))
        self.platform.add_source(os.path.join(src_dir, "upar_arbiter",    "upar_arbiter.v"))

        self.specials += Instance("GW5APCIEPHY_Top", **self.ip_params)
