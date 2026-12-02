#
# This file is part of LitePCIe.
#
# Copyright (c) 2015-2023 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import os

from migen import *
from migen.genlib.cdc import MultiReg

from litex.gen import *

from litex.soc.interconnect.csr import *
from litex.soc.cores.clock import S7MMCM

from litepcie.common import *
from litepcie.phy.common import *

# S7PCIEPHY ----------------------------------------------------------------------------------------

class S7PCIEPHY(LiteXModule):
    endianness      = "big"
    qword_aligned   = False
    ext_cfg_base    = 0x6b # First user-implemented extended configuration DWORD.
    gt_channel_path = {
        "gtp": "gtp_channel.gtpe2_channel_i",
        "gtx": "gtx_channel.gtxe2_channel_i",
    }
    def __init__(self, platform, pads, data_width=64,  cd="sys",
        # PCIe hardblock parameters.
        pcie_data_width              = None,
        refclk_freq                  = 100e6,
        bar0_size                    = 0x100000,
        msi_type                     = "msi",
        with_ptm                     = False,
        mode                         = "Endpoint",
        with_cfg_mgmt                = False,
        with_perst_refclk_gating     = False,
        # MMCM parameters.
        mmcm_clk125_buf              = "bufg",
        mmcm_clk250_buf              = "bufg",
        mmcm_speedgrade              = -2,
        pclk_mux_direct_from_mmcm    = False,
        with_tph                     = False,
    ):
        # Streams ----------------------------------------------------------------------------------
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
            CSRField("ltssm", size=6, description="LTSSM State"),
        ])
        self._msi_enable        = CSRStatus(description="MSI Enable Status. ``1``: MSI is enabled.")
        self._msix_enable       = CSRStatus(description="MSI-X Enable Status. ``1``: MSI-X is enabled.")
        self._bus_master_enable = CSRStatus(description="Bus Mastering Status. ``1``: Bus Mastering enabled.")
        self._max_request_size  = CSRStatus(16, description="Negiotiated Max Request Size (in bytes).")
        self._max_payload_size  = CSRStatus(16, description="Negiotiated Max Payload Size (in bytes).")

        # Parameters/Locals ------------------------------------------------------------------------
        assert mode in ["Endpoint", "RootPort"]
        self.mode = mode

        if pcie_data_width is None: pcie_data_width = data_width
        self.platform         = platform
        self.data_width       = data_width
        self.pcie_data_width  = pcie_data_width
        self.refclk_freq      = refclk_freq
        self.msi_type         = msi_type
        self.with_ptm         = with_ptm
        self.with_tph         = with_tph
        if with_tph:
            if with_ptm or mode != "Endpoint":
                raise ValueError("TPH requires a 7-Series Endpoint with a free extended capability interface")
            self.tph_reset = Signal()
            self.specials += MultiReg(ResetSignal("pcie"), self.tph_reset, odomain=cd, reset=1)

        # Optional local Configuration Management interface (pcie clock domain), exposed with the
        # same signal names as USPPCIEPHY so PHY-agnostic users (e.g. LiteNVMe's RootCfgMgmt) can
        # drive the Root Port's own configuration space. When disabled (default), the cfg_mgmt
        # port stays tied off -> behavior is unchanged.
        self.with_cfg_mgmt = with_cfg_mgmt
        if with_cfg_mgmt:
            self.cfg_mgmt_addr            = Signal(10)  # DWORD address into local config space.
            self.cfg_mgmt_function_number = Signal(8)   # Unused on 7-series (single function).
            self.cfg_mgmt_write           = Signal()
            self.cfg_mgmt_write_data      = Signal(32)
            self.cfg_mgmt_byte_enable     = Signal(4, reset=0b1111)
            self.cfg_mgmt_read            = Signal()
            self.cfg_mgmt_read_data       = Signal(32)
            self.cfg_mgmt_read_write_done = Signal()

        self.id               = Signal(16, reset_less=True)
        self.bar0_size        = bar0_size
        self.bar0_mask        = get_bar_mask(bar0_size)
        self.bar0_scale, self.bar0_size_config = get_bar_size_config(bar0_size)
        self.max_request_size = Signal(16, reset_less=True)
        self.max_payload_size = Signal(16, reset_less=True)

        self.config           = {}
        self.external_hard_ip = False

        # # #

        self.nlanes = nlanes = len(pads.tx_p)

        assert nlanes          in [1, 2, 4, 8]
        assert data_width      in [64, 128]
        assert pcie_data_width in [64, 128]
        assert refclk_freq     in [100e6, 125e6, 250e6]
        userclk_freqs = {
            (1,  64) : 125e6,
            (1, 128) : 125e6,
            (2,  64) : 125e6,
            (2, 128) : 125e6,
            (4,  64) : 250e6,
            (4, 128) : 125e6,
            (8, 128) : 250e6,
        }
        if (nlanes, pcie_data_width) not in userclk_freqs:
            raise ValueError(
                f"S7PCIEPHY: Gen2 x{nlanes} does not support a {pcie_data_width}-bit PCIe "
                "datapath.")
        self.userclk_freq = userclk_freqs[nlanes, pcie_data_width]

        # Clocking / Reset -------------------------------------------------------------------------
        self.pcie_refclk = pcie_refclk = Signal()
        self.pcie_rst_n  = pcie_rst_n  = Signal(reset=1)
        if hasattr(pads, "rst_n"):
            self.comb += If(pads.rst_n == 0, pcie_rst_n.eq(0))
        self.specials += Instance("IBUFDS_GTE2",
            i_CEB = (~pcie_rst_n) if with_perst_refclk_gating else 0,
            i_I   = pads.clk_p,
            i_IB  = pads.clk_n,
            o_O   = pcie_refclk
        )
        platform.add_period_constraint(pads.clk_p, 1e9/refclk_freq)
        self.cd_pcie = ClockDomain()

        # TX (FPGA --> HOST) CDC / Data Width Conversion -------------------------------------------
        self.tx_datapath = PHYTXDatapath(
            core_data_width = data_width,
            pcie_data_width = pcie_data_width,
            clock_domain    = cd)
        self.comb += self.sink.connect(self.tx_datapath.sink)
        s_axis_tx = self.tx_datapath.source

        # RX (HOST --> FPGA) CDC / Data Width Conversion -------------------------------------------
        self.rx_datapath = PHYRXDatapath(
            core_data_width = data_width,
            pcie_data_width = pcie_data_width,
            clock_domain    = cd,
            with_aligner    = True)
        m_axis_rx = self.rx_datapath.sink
        self.comb += self.rx_datapath.source.connect(self.source)

        # MSI CDC ----------------------------------------------------------------------------------
        if self.mode == "Endpoint":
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
        else:
            cfg_msi = None

        # Hard IP Configuration --------------------------------------------------------------------

        def convert_size(command, size, max_size):
            cases = {}
            value = 128
            for i in range(6):
                cases[i] = size.eq(value)
                value = min(value*2, max_size)
            return Case(command, cases)

        bus_number      = Signal(8)
        device_number   = Signal(5)
        function_number = Signal(3)
        command         = Signal(16)
        dcommand        = Signal(16)
        self.comb += [
            convert_size(dcommand[12:15], self.max_request_size, max_size=512),
            convert_size(dcommand[5:8],   self.max_payload_size, max_size=512),
            self.id.eq(Cat(function_number, device_number, bus_number)),
        ]
        self.comb += [
            self._bus_master_enable.status.eq(command[2]),
            self._max_request_size.status.eq(self.max_request_size),
            self._max_payload_size.status.eq(self.max_payload_size),
        ]

        # Hard IP Clocking -------------------------------------------------------------------------

        # Signals.
        pipe_txoutclk      = Signal()
        pipe_txoutclk_bufg = Signal()
        pipe_pclk_sel      = Signal(nlanes)

        # Clock Domains.
        self.cd_clk125   = ClockDomain()
        self.cd_clk250   = ClockDomain()
        self.cd_userclk1 = ClockDomain()
        self.cd_userclk2 = ClockDomain()
        self.cd_pclk     = ClockDomain()
        if pclk_mux_direct_from_mmcm:
            self.cd_pclk125 = ClockDomain()
            self.cd_pclk250 = ClockDomain()

        # MMCM.
        userclk1_freq = {1:125e6, 2:125e6, 4:250e6, 8:500e6}[nlanes]
        userclk2_freq = self.userclk_freq
        self.mmcm = mmcm = S7MMCM(speedgrade=mmcm_speedgrade)
        self.specials += Instance("BUFG",
            i_I = pipe_txoutclk,
            o_O = pipe_txoutclk_bufg,
        )
        mmcm.register_clkin(pipe_txoutclk_bufg, refclk_freq)
        mmcm.create_clkout(self.cd_clk125,           125e6, margin=0, buf=mmcm_clk125_buf)
        mmcm.create_clkout(self.cd_clk250,           250e6, margin=0, buf=mmcm_clk250_buf)
        mmcm.create_clkout(self.cd_userclk1, userclk1_freq, margin=0)
        mmcm.create_clkout(self.cd_userclk2, userclk2_freq, margin=0)
        if pclk_mux_direct_from_mmcm:
            # Drive the PIPE pclk mux directly from dedicated MMCM outputs while
            # keeping clk125/clk250 available through normal buffers.
            mmcm.create_clkout(self.cd_pclk125, 125e6, margin=0, buf=None, with_reset=False)
            mmcm.create_clkout(self.cd_pclk250, 250e6, margin=0, buf=None, with_reset=False)

        # PClk Selection.
        pipe_pclk_sel_r = Signal(nlanes)
        pclk_sel        = Signal()
        self.specials += MultiReg(pipe_pclk_sel, pipe_pclk_sel_r, "pclk")
        self.sync.pclk += [
            If(pipe_pclk_sel_r == (2**nlanes - 1), pclk_sel.eq(1)),
            If(pipe_pclk_sel_r ==               0, pclk_sel.eq(0)),
        ]
        pclk_mux_i0 = ClockSignal("pclk125") if pclk_mux_direct_from_mmcm else ClockSignal("clk125")
        pclk_mux_i1 = ClockSignal("pclk250") if pclk_mux_direct_from_mmcm else ClockSignal("clk250")
        self.specials += [
            Instance("BUFGCTRL",
                i_CE0 = 0b1,
                i_CE1 = 0b1,
                i_I0  = pclk_mux_i0,
                i_I1  = pclk_mux_i1,
                i_S0  = (pclk_sel == 0),
                i_S1  = (pclk_sel == 1),
                o_O   = ClockSignal("pclk"),
            )
        ]
        pclk_sel.attr.add("keep")
        platform.add_platform_command("set_false_path -through [get_nets {{*pclk_sel}}]")

        # Hard IP ----------------------------------------------------------------------------------
        m_axis_rx_tlast = Signal()
        m_axis_rx_tkeep = Signal(pcie_data_width//8)
        m_axis_rx_tuser = Signal(32)
        self.cfg_aer_ecrc_gen_en = cfg_aer_ecrc_gen_en = Signal()
        self.s_axis_tx_tuser = s_axis_tx_tuser = Signal(4)
        self.comb += s_axis_tx_tuser.eq(cfg_aer_ecrc_gen_en)

        if self.mode == "Endpoint":
            irq_ports = dict(
                i_cfg_interrupt            = cfg_msi.valid,
                o_cfg_interrupt_rdy        = cfg_msi.ready,
                i_cfg_interrupt_di         = cfg_msi.dat,
                o_cfg_interrupt_msienable  = self.add_resync(self._msi_enable.status,  "sys"),
                o_cfg_interrupt_msixenable = self.add_resync(self._msix_enable.status, "sys"),
            )
        else:
            irq_ports = dict(
                i_cfg_interrupt            = 0,
                o_cfg_interrupt_rdy        = Open(),
                i_cfg_interrupt_di         = 0,
                o_cfg_interrupt_msienable  = Open(),
                o_cfg_interrupt_msixenable = Open(),
            )

        if self.mode == "RootPort":
            cfg_msg_received = Signal()
            cfg_msg_data     = Signal(8)
            cfg_msg_ports = dict(
                o_cfg_msg_received = cfg_msg_received,
                o_cfg_msg_data     = cfg_msg_data,
            )
        else:
            cfg_msg_ports = dict(
                o_cfg_msg_received = Open(),
                o_cfg_msg_data     = Open(),
            )

        self.pcie_phy_params = dict(
            # PCI Express Interface ----------------------------------------------------------------
            # Clk/Rst
            i_sys_clk                                    = pcie_refclk,
            i_sys_rst_n                                  = pcie_rst_n,

            # TX
            o_pci_exp_txp                                = pads.tx_p,
            o_pci_exp_txn                                = pads.tx_n,

            # RX
            i_pci_exp_rxp                                = pads.rx_p,
            i_pci_exp_rxn                                = pads.rx_n,

            # PIPE Clocking Interface --------------------------------------------------------------
            i_pipe_pclk_in                               = ClockSignal("pclk"),
            o_pipe_txoutclk_out                          = pipe_txoutclk,
            o_pipe_rxoutclk_out                          = Open(),
            o_pipe_pclk_sel_out                          = pipe_pclk_sel,
            o_pipe_gen3_out                              = Open(),
            i_pipe_rxusrclk_in                           = ClockSignal("pclk"),
            i_pipe_rxoutclk_in                           = 0,
            i_pipe_dclk_in                               = ClockSignal("clk125"),
            i_pipe_userclk1_in                           = ClockSignal("userclk1"),
            i_pipe_userclk2_in                           = ClockSignal("userclk2"),
            i_pipe_oobclk_in                             = ClockSignal("pclk"),
            i_pipe_mmcm_lock_in                          = mmcm.locked,
            i_pipe_mmcm_rst_n                            = 1,

            # AXI-S Interface ----------------------------------------------------------------------
            # Common
            o_user_clk_out                               = ClockSignal("pcie"),
            o_user_reset_out                             = ResetSignal("pcie"),
            o_user_lnk_up                                = self.add_resync(self._link_status.fields.status, "sys"),
            o_user_app_rdy                               = Open(),

            # TX
            o_tx_buf_av                                  = Open(),
            o_tx_err_drop                                = Open(),
            o_tx_cfg_req                                 = Open(),
            i_tx_cfg_gnt                                 = 1,
            i_s_axis_tx_tvalid                           = s_axis_tx.valid,
            i_s_axis_tx_tlast                            = s_axis_tx.last,
            o_s_axis_tx_tready                           = s_axis_tx.ready,
            i_s_axis_tx_tdata                            = s_axis_tx.dat,
            i_s_axis_tx_tkeep                            = s_axis_tx.be,
            i_s_axis_tx_tuser                            = s_axis_tx_tuser,

            # RX
            i_rx_np_ok                                   = 1,
            i_rx_np_req                                  = 1,
            o_m_axis_rx_tvalid                           = m_axis_rx.valid,
            o_m_axis_rx_tlast                            = m_axis_rx_tlast,
            i_m_axis_rx_tready                           = m_axis_rx.ready,
            o_m_axis_rx_tdata                            = m_axis_rx.dat,
            o_m_axis_rx_tkeep                            = m_axis_rx_tkeep,
            o_m_axis_rx_tuser                            = m_axis_rx_tuser,

            # Flow Control
            o_fc_cpld                                    = Open(),
            o_fc_cplh                                    = Open(),
            o_fc_npd                                     = Open(),
            o_fc_nph                                     = Open(),
            o_fc_pd                                      = Open(),
            o_fc_ph                                      = Open(),
            i_fc_sel                                     = 0,

            # Management Interface -----------------------------------------------------------------
            o_cfg_mgmt_do                                = self.cfg_mgmt_read_data       if with_cfg_mgmt else Open(),
            o_cfg_mgmt_rd_wr_done                        = self.cfg_mgmt_read_write_done if with_cfg_mgmt else Open(),
            i_cfg_mgmt_di                                = self.cfg_mgmt_write_data      if with_cfg_mgmt else 0,
            i_cfg_mgmt_byte_en                           = self.cfg_mgmt_byte_enable     if with_cfg_mgmt else 0,
            i_cfg_mgmt_dwaddr                            = self.cfg_mgmt_addr            if with_cfg_mgmt else 0,
            i_cfg_mgmt_wr_en                             = self.cfg_mgmt_write           if with_cfg_mgmt else 0,
            i_cfg_mgmt_rd_en                             = self.cfg_mgmt_read            if with_cfg_mgmt else 0,
            i_cfg_mgmt_wr_readonly                       = 0,
            i_cfg_mgmt_wr_rw1c_as_rw                     = 0,

            # Error Reporting Interface ------------------------------------------------------------
            i_cfg_err_ecrc                               = 0,
            i_cfg_err_ur                                 = 0,
            i_cfg_err_cpl_timeout                        = 0,
            i_cfg_err_cpl_unexpect                       = 0,
            i_cfg_err_cpl_abort                          = 0,
            i_cfg_err_posted                             = 0,
            i_cfg_err_cor                                = 0,
            i_cfg_err_atomic_egress_blocked              = 0,
            i_cfg_err_internal_cor                       = 0,
            i_cfg_err_malformed                          = 0,
            i_cfg_err_mc_blocked                         = 0,
            i_cfg_err_poisoned                           = 0,
            i_cfg_err_norecovery                         = 0,
            i_cfg_err_tlp_cpl_header                     = 0,
            o_cfg_err_cpl_rdy                            = Open(),
            i_cfg_err_locked                             = 0,
            i_cfg_err_acs                                = 0,
            i_cfg_err_internal_uncor                     = 0,

            # AER interface ------------------------------------------------------------------------
            i_cfg_err_aer_headerlog                      = 0,
            i_cfg_aer_interrupt_msgnum                   = 0,
            o_cfg_err_aer_headerlog_set                  = Open(),
            o_cfg_aer_ecrc_check_en                      = Open(),
            o_cfg_aer_ecrc_gen_en                        = cfg_aer_ecrc_gen_en,

            i_cfg_turnoff_ok                             = 0,
            i_cfg_trn_pending                            = 0,
            i_cfg_pm_halt_aspm_l0s                       = 0,
            i_cfg_pm_halt_aspm_l1                        = 0,
            i_cfg_pm_force_state_en                      = 0,
            i_cfg_pm_force_state                         = 0,
            i_cfg_dsn                                    = 0,
            i_cfg_pm_send_pme_to                         = 0,
            i_cfg_ds_bus_number                          = 0,
            i_cfg_ds_device_number                       = 0,
            i_cfg_ds_function_number                     = 0,
            i_cfg_pm_wake                                = 0,

            # Interrupt Interface ------------------------------------------------------------------
            i_cfg_interrupt_assert                       = 0,
            o_cfg_interrupt_do                           = Open(),
            o_cfg_interrupt_mmenable                     = Open(),
            o_cfg_interrupt_msixfm                       = Open(),
            i_cfg_interrupt_stat                         = 0,
            i_cfg_pciecap_interrupt_msgnum               = 0,

            # Configuration Interface --------------------------------------------------------------
            o_cfg_status                                 = Open(),
            o_cfg_command                                = self.add_resync(command, "sys"),
            o_cfg_dstatus                                = Open(),
            o_cfg_dcommand                               = self.add_resync(dcommand, "sys"),
            o_cfg_lstatus                                = Open(),
            o_cfg_lcommand                               = Open(),
            o_cfg_dcommand2                              = Open(),
            o_cfg_pcie_link_state                        = Open(),
            o_cfg_to_turnoff                             = Open(),
            o_cfg_bus_number                             = self.add_resync(bus_number,      "sys"),
            o_cfg_device_number                          = self.add_resync(device_number,   "sys"),
            o_cfg_function_number                        = self.add_resync(function_number, "sys"),

            o_cfg_pmcsr_pme_en                           = Open(),
            o_cfg_pmcsr_powerstate                       = Open(),
            o_cfg_pmcsr_pme_status                       = Open(),
            o_cfg_received_func_lvl_rst                  = Open(),
            o_cfg_bridge_serr_en                         = Open(),
            o_cfg_slot_control_electromech_il_ctl_pulse  = Open(),
            o_cfg_root_control_syserr_corr_err_en        = Open(),
            o_cfg_root_control_syserr_non_fatal_err_en   = Open(),
            o_cfg_root_control_syserr_fatal_err_en       = Open(),
            o_cfg_root_control_pme_int_en                = Open(),
            o_cfg_aer_rooterr_corr_err_reporting_en      = Open(),
            o_cfg_aer_rooterr_non_fatal_err_reporting_en = Open(),
            o_cfg_aer_rooterr_fatal_err_reporting_en     = Open(),
            o_cfg_aer_rooterr_corr_err_received          = Open(),
            o_cfg_aer_rooterr_non_fatal_err_received     = Open(),
            o_cfg_aer_rooterr_fatal_err_received         = Open(),

            # VC Interface -------------------------------------------------------------------------
            o_cfg_vc_tcvc_map                            = Open(),

            o_cfg_msg_received_pm_as_nak                 = Open(),
            o_cfg_msg_received_setslotpowerlimit         = Open(),
            o_cfg_msg_received_err_cor                   = Open(),
            o_cfg_msg_received_err_non_fatal             = Open(),
            o_cfg_msg_received_err_fatal                 = Open(),
            o_cfg_msg_received_pm_pme                    = Open(),
            o_cfg_msg_received_pme_to_ack                = Open(),
            o_cfg_msg_received_assert_int_a              = Open(),
            o_cfg_msg_received_assert_int_b              = Open(),
            o_cfg_msg_received_assert_int_c              = Open(),
            o_cfg_msg_received_assert_int_d              = Open(),
            o_cfg_msg_received_deassert_int_a            = Open(),
            o_cfg_msg_received_deassert_int_b            = Open(),
            o_cfg_msg_received_deassert_int_c            = Open(),
            o_cfg_msg_received_deassert_int_d            = Open(),

            # Physical Layer Interface -------------------------------------------------------------
            i_pl_directed_link_change                    = 0,
            i_pl_directed_link_width                     = 0,
            i_pl_directed_link_speed                     = 0,
            i_pl_directed_link_auton                     = 0,
            i_pl_upstream_prefer_deemph                  = 1,
            o_pl_sel_lnk_rate                            = self.add_resync(self._link_status.fields.rate,  "sys"),
            o_pl_sel_lnk_width                           = self.add_resync(self._link_status.fields.width, "sys"),
            o_pl_ltssm_state                             = self.add_resync(self._link_status.fields.ltssm, "sys"),
            o_pl_lane_reversal_mode                      = Open(),
            o_pl_phy_lnk_up                              = Open(),
            o_pl_tx_pm_state                             = Open(),
            o_pl_rx_pm_state                             = Open(),
            o_pl_link_upcfg_cap                          = Open(),
            o_pl_link_gen2_cap                           = Open(),
            o_pl_link_partner_gen2_supported             = Open(),
            o_pl_initial_link_width                      = Open(),
            o_pl_directed_change_done                    = Open(),
            o_pl_received_hot_rst                        = Open(),
            i_pl_transmit_hot_rst                        = 0,
            i_pl_downstream_deemph_source                = 0,

            # PCIe DRP Interface -------------------------------------------------------------------
            i_pcie_drp_clk                               = 1,
            i_pcie_drp_en                                = 0,
            i_pcie_drp_we                                = 0,
            i_pcie_drp_addr                              = 0,
            i_pcie_drp_di                                = 0,
            o_pcie_drp_rdy                               = Open(),
            o_pcie_drp_do                                = Open(),
        )

        self.pcie_phy_params.update(irq_ports)
        self.pcie_phy_params.update(cfg_msg_ports)

        if pcie_data_width == 128:
            # In 128-bit mode the hard IP does not drive m_axis_rx_tlast/tkeep (tlast is 0 and
            # tkeep is all-ones on every beat); packet boundaries come from the is_sof/is_eof
            # markers of m_axis_rx_tuser, so both last and the byte enables are derived from them.
            self.submodules.rx_markers = rx_markers = PHYRX128BMarkerDecoder()
            self.comb += [
                rx_markers.is_sof.eq(m_axis_rx_tuser[10:15]), # Start of a new packet header in m_axis_rx_tdata.
                rx_markers.is_eof.eq(m_axis_rx_tuser[17:22]), # End of a packet in m_axis_rx_tdata.
                m_axis_rx.first.eq(rx_markers.first),
                m_axis_rx.last.eq( rx_markers.last),
                m_axis_rx.be.eq(   rx_markers.be),
                self.rx_datapath.aligner.first_dword.eq(rx_markers.first_dword),
            ]
        else:
            self.comb += [
                m_axis_rx.first.eq(0),
                m_axis_rx.last.eq(m_axis_rx_tlast),
                m_axis_rx.be.eq(m_axis_rx_tkeep),
            ]

    # PTM Receive Sniffer --------------------------------------------------------------------------

    def create_ptm_sniffer(self):
        """Create a PTM receive sniffer to register in the endpoint's SoC."""
        from litepcie.frontend.ptm.sniffer import S7PCIePTMSniffer
        if self.nlanes == 1:
            return S7PCIePTMSniffer(self)
        from litepcie.frontend.ptm.pipe import S7PCIePTMMultiLaneSniffer
        return S7PCIePTMMultiLaneSniffer(self)

    # Resync Helper --------------------------------------------------------------------------------

    def add_resync(self, sig, clk="sys"):
        _sig = Signal.like(sig)
        self.specials += MultiReg(_sig, sig, clk)
        return _sig

    # LTSSM Tracer ---------------------------------------------------------------------------------
    def add_ltssm_tracer(self):
        self.ltssm_tracer = LTSSMTracer(self._link_status.fields.ltssm)

    # External QPLL (Sharing) ----------------------------------------------------------------------
    def use_external_qpll(self, qpll_channel):
        self.pcie_phy_params.update(
            # QPLL DRP Interface (not used).
            i_qpll_drp_crscode   = 0,
            i_qpll_drp_fsm       = 0,
            i_qpll_drp_done      = 1,
            i_qpll_drp_reset     = 0,
            o_qpll_drp_clk       = Open(),
            o_qpll_drp_rst_n     = Open(),
            o_qpll_drp_ovrd      = Open(),
            o_qpll_drp_gen3      = Open(),
            o_qpll_drp_start     = Open(),

            # QPLL Clk Interface.
            i_qpll_qplllock      = qpll_channel.lock,
            i_qpll_qplloutclk    = qpll_channel.clk,
            i_qpll_qplloutrefclk = qpll_channel.refclk,
            o_qpll_qplld         = Open(),
            o_qpll_qpllreset     = qpll_channel.reset,
        )
        self.config.update({
            "mode_selection"   : "Advanced",
            "en_ext_gt_common" : True,
        })

    # Hard IP sources ------------------------------------------------------------------------------
    def update_config(self, config):
        self.config.update(config)

    def add_gt_loc_constraints(self, locs, gt_type=None, by_pipe_lane=True):
        if gt_type is None:
            gt_type = "gtp" if self.platform.device.startswith("xc7a") else "gtx"
        gt_channel_path = self.gt_channel_path[gt_type]

        commands = self.platform.toolchain.pre_placement_commands
        commands.append(
            "reset_property LOC "
            "[get_cells -hierarchical -filter "
            f"{{{{NAME=~pcie_s7/*{gt_channel_path}}}}}]"
        )
        if by_pipe_lane:
            for lane, loc in enumerate(locs):
                commands.append(
                    "set_property LOC "
                    f"{loc} "
                    "[get_cells -hierarchical -filter "
                    f"{{{{NAME=~pcie_s7/*pipe_lane[{lane}].gt_wrapper_i/{gt_channel_path}}}}}]"
                )
        else:
            assert len(locs) == 1
            commands.append(
                "set_property LOC "
                f"{locs[0]} "
                f"[get_cells -hierarchical -filter {{{{NAME=~pcie_s7/*{gt_channel_path}}}}}]"
            )

    def add_sources(self, platform, phy_path, phy_filename=None, user_config=None):
        if phy_filename is not None:
            platform.add_ip(os.path.join(phy_path, phy_filename))
        else:
            # Device identification.
            device_id = 7020 + self.nlanes

            # Link / clocks.
            link_speed         = "5.0_GT/s"
            maximum_link_width = f"X{self.nlanes}"
            ref_clk_freq       = f"{int(self.refclk_freq/1e6)}_MHz"
            user_clk_freq      = int(self.userclk_freq/1e6)

            # Interface.
            interface_width = f"{self.pcie_data_width}_bit"
            max_payload     = "512_bytes" if self.nlanes != 8 else "256_bytes"

            # BAR0.
            bar0_scale = self.bar0_scale
            bar0_size  = self.bar0_size_config

            # Target link speed.
            trgt_link_speed = "4'h2"

            config = {
                # Core.
                "Device_ID"          : device_id,
                "PCIe_Blk_Locn"      : "X0Y0",

                # Link.
                "Link_Speed"         : link_speed,
                "Maximum_Link_Width" : maximum_link_width,
                "Trgt_Link_Speed"    : trgt_link_speed,

                # Clocks.
                "Ref_Clk_Freq"       : ref_clk_freq,
                "User_Clk_Freq"      : user_clk_freq,

                # Interface.
                "Interface_Width"    : interface_width,
                "Max_Payload_Size"   : max_payload,

                # Buffers.
                "Buf_Opt_BMA"        : True,
                "Trans_Buf_Pipeline" : None,

                # BAR0.
                "Bar0_Enabled"       : True,
                "Bar0_Type"          : "Memory",
                "Bar0_64bit"         : False,
                "Bar0_Prefetchable"  : False,
                "Bar0_Scale"         : bar0_scale,
                "Bar0_Size"          : bar0_size,
            }

            # Interrupts parameters.
            assert self.msi_type in ["msi", "msi-multi-vector", "msi-x"]
            config.update({
                "Legacy_Interrupt" : None,
                "IntX_Generation"  : False,
            })
            if self.msi_type in ["msi", "msi-multi-vector"]:
                config.update({
                    "MSI_64b"                  : False,
                    "Multiple_Message_Capable" : "1_vector",  # FIXME for multi-vector.
                })
            if self.msi_type == "msi-x":
                config.update({
                    "mode_selection"    : "Advanced",
                    "MSI_Enabled"       : False,
                    "MSIx_Enabled"      : True,
                    "MSIx_Table_Size"   : "20",   # Hexa.
                    "MSIx_Table_Offset" : "2000", # Hexa, should match CSR_PCIE_MSI_TABLE_BASE.
                    "MSIx_PBA_Offset"   : "1808", # Hexa, should match CSR_PCIE_MSI_PBA_ADDR.
                })

            # Extended Capabilities Registers.
            if self.with_ptm or self.with_tph:
                config.update({
                    "EXT_PCI_CFG_Space"      : True,
                    "EXT_PCI_CFG_Space_Addr" : f"{self.ext_cfg_base:02X}", # DWORD address.
                })

            # RootPort mode.
            if self.mode == "RootPort":
                config.update({
                    "Device_Port_Type"         : "Root_Port_of_PCI_Express_Root_Complex",
                    "Base_Class_Menu"          : "Bridge_device",
                    "Sub_Class_Interface_Menu" : "Host_bridge",
                    "Class_Code_Base"          : "06",
                    "Class_Code_Sub"           : "00",
                })
                config.setdefault("Bar0_Type", "Memory")

            # User/Custom Config.
            config.update(self.config)

            # Tcl generation.
            ip_tcl = []
            ip_tcl.append("create_ip -vendor xilinx.com -name pcie_7x -module_name pcie_s7")
            ip_tcl.append("set obj [get_ips pcie_s7]")
            ip_tcl.append("set_property -dict [list \\")
            for config, value in config.items():
                ip_tcl.append("CONFIG.{} {} \\".format(config, '{{' + str(value) + '}}'))
            ip_tcl.append(f"] $obj")
            ip_tcl.append("synth_ip $obj")
            platform.toolchain.pre_synthesis_commands += ip_tcl

        # Reset LOC constraints on GTPE2_COMMON and BRAM36 from .xci (keep timing constraints only).
        if "en_ext_gt_common" not in self.config.keys():
            if platform.device.startswith("xc7a"):
                platform.toolchain.pre_placement_commands.append("reset_property LOC [get_cells -hierarchical -filter {{NAME=~pcie_s7/*gtp_common.gtpe2_common_i}}]")
            else:
                platform.toolchain.pre_placement_commands.append("reset_property LOC [get_cells -hierarchical -filter {{NAME=~pcie_s7/*gtx_common.gtxe2_common_i}}]")
        if self.nlanes != 8:
            platform.toolchain.pre_placement_commands.append("reset_property LOC [get_cells -hierarchical -filter {{NAME=~pcie_s7/*genblk*.bram36_tdp_bl.bram36_tdp_bl}}]")

    # External Hard IP -----------------------------------------------------------------------------
    def use_external_hard_ip(self, hard_ip_path, hard_ip_filename):
        self.external_hard_ip = True
        self.add_sources(self.platform, hard_ip_path, hard_ip_filename)

    # Finalize -------------------------------------------------------------------------------------
    def do_finalize(self):
        if not self.external_hard_ip:
            phy_path     = "xilinx_s7_gen2"
            self.add_sources(self.platform,
                phy_path     = os.path.join(os.path.abspath(os.path.dirname(__file__)), phy_path),
            )
        self.specials += Instance("pcie_s7", **self.pcie_phy_params)
