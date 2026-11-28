"""
OpenFlow 1.3 SDN Controller Adapter for Sintra (OS-Ken / Ryu compatible).

Demonstrates southbound portability of Sintra's decoupled architecture:
reuses the exact same `AdaptivePathEngine` and `NorthboundRESTServer` from
`sdn_testbed.path_engine`, replacing only the OpenFlow 1.0 POX flow-mod
emitter with OpenFlow 1.3 (`OFPFlowMod` + `OFPMatch` + `OFPInstructionActions`)
make-before-break programming.

Run on Linux with OS-Ken installed (`pip install os-ken`):
    PYTHONPATH=/path/to/Sintra osken-manager sdn_testbed/osken_sintra_controller.py
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from sdn_testbed.path_engine import (
    AdaptivePathEngine,
    DEFAULT_HOST_ATTACHMENT,
    NorthboundRESTServer,
    PATH_NAMES,
)

try:
    from os_ken.base import app_manager
    from os_ken.controller import ofp_event
    from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
    from os_ken.ofproto import ofproto_v1_3

    OSKEN_AVAILABLE = True
    OF_BACKEND = "os_ken"
except ImportError:
    try:
        from ryu.base import app_manager
        from ryu.controller import ofp_event
        from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
        from ryu.ofproto import ofproto_v1_3

        OSKEN_AVAILABLE = True
        OF_BACKEND = "ryu"
    except ImportError:
        OSKEN_AVAILABLE = False
        OF_BACKEND = "mock"
        app_manager = None
        ofp_event = None
        CONFIG_DISPATCHER = None
        MAIN_DISPATCHER = None
        ofproto_v1_3 = None

        def set_ev_cls(*_args: Any, **_kwargs: Any):  # type: ignore[misc]
            def _decorator(fn: Any) -> Any:
                return fn
            return _decorator


logger = logging.getLogger("sintra.of13")


class SintraOpenFlow13Adapter:
    """Protocol-focused OpenFlow 1.3 make-before-break path installer.

    Decoupled from the OS-Ken app container so OpenFlow 1.3 rule ordering,
    IPv4/ARP match fields, and obsolete transit-switch pruning can be
    exhaustively unit-tested on any OS (including Windows/macOS CI).
    """

    FLOW_PRIORITY_DATA = 200
    FLOW_PRIORITY_ARP = 150
    ETH_TYPE_IPV4 = 0x0800
    ETH_TYPE_ARP = 0x0806

    def __init__(
        self,
        engine: Optional[AdaptivePathEngine] = None,
        rest_host: str = "127.0.0.1",
        rest_port: int = 8080,
        policy: str = "sintra",
        cooldown: float = 10.0,
        decay_half_life: float = 45.0,
        start_rest: bool = False,
        flow_pairs: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.engine = engine or AdaptivePathEngine(
            src_dpid=1,
            dst_dpid=5,
            policy=policy,
            cooldown_seconds=cooldown,
            penalty_decay_half_life_s=decay_half_life,
        )
        self.datapaths: Dict[int, Any] = {}
        self._lock = threading.RLock()
        self.flow_pairs: List[Tuple[str, str]] = (
            list(flow_pairs) if flow_pairs else [("10.0.0.1", "10.0.0.2")]
        )
        self.rest_server = NorthboundRESTServer(
            engine=self.engine,
            host=rest_host,
            port=rest_port,
            on_reroute=self.handle_reroute_callback,
        )
        self.rest_bound_address: Optional[Tuple[str, int]] = None
        if start_rest:
            self.rest_bound_address = self.rest_server.start()

    def register_datapath(self, datapath: Any) -> None:
        """Register an OpenFlow 1.3 switch datapath and install active path rules."""
        dpid = int(datapath.id)
        with self._lock:
            self.datapaths[dpid] = datapath
            self._install_table_miss(datapath)
            self.install_bidirectional_path(self.engine.active_path)

    def unregister_datapath(self, dpid: int) -> None:
        with self._lock:
            self.datapaths.pop(int(dpid), None)

    def _install_table_miss(self, datapath: Any) -> None:
        """Install lowest-priority OF 1.3 table-miss entry sending unmatched packets to controller."""
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        match = parser.OFPMatch()
        actions = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        mod = parser.OFPFlowMod(
            datapath=datapath,
            table_id=0,
            priority=0,
            match=match,
            instructions=inst,
        )
        datapath.send_msg(mod)

    def _send_of13_flow_add(
        self,
        dpid: int,
        eth_type: int,
        src_ip: str,
        dst_ip: str,
        out_port: int,
        priority: int,
    ) -> bool:
        datapath = self.datapaths.get(dpid)
        if datapath is None:
            return False
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        if eth_type == self.ETH_TYPE_IPV4:
            match = parser.OFPMatch(eth_type=eth_type, ipv4_src=src_ip, ipv4_dst=dst_ip)
        else:
            match = parser.OFPMatch(eth_type=eth_type, arp_spa=src_ip, arp_tpa=dst_ip)

        actions = [parser.OFPActionOutput(out_port)]
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        mod = parser.OFPFlowMod(
            datapath=datapath,
            table_id=0,
            command=ofproto.OFPFC_ADD,
            priority=priority,
            match=match,
            instructions=inst,
        )
        datapath.send_msg(mod)
        return True

    def _send_of13_flow_delete(self, dpid: int, src_ip: str, dst_ip: str) -> int:
        datapath = self.datapaths.get(dpid)
        if datapath is None:
            return 0
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        sent = 0
        for eth_type in (self.ETH_TYPE_IPV4, self.ETH_TYPE_ARP):
            if eth_type == self.ETH_TYPE_IPV4:
                match = parser.OFPMatch(eth_type=eth_type, ipv4_src=src_ip, ipv4_dst=dst_ip)
            else:
                match = parser.OFPMatch(eth_type=eth_type, arp_spa=src_ip, arp_tpa=dst_ip)
            mod = parser.OFPFlowMod(
                datapath=datapath,
                table_id=0,
                command=ofproto.OFPFC_DELETE,
                out_port=ofproto.OFPP_ANY,
                out_group=ofproto.OFPG_ANY,
                match=match,
            )
            datapath.send_msg(mod)
            sent += 1
        return sent

    def install_bidirectional_path(
        self,
        path: List[int],
        old_path: Optional[List[int]] = None,
    ) -> int:
        """Install OpenFlow 1.3 rules in make-before-break order; return flow_mod count."""
        if len(path) < 2:
            return 0

        with self._lock:
            hops = self.engine.get_path_ports(path)
            if not hops:
                return 0

            mod_count = 0
            for src_ip, dst_ip in self.flow_pairs:
                # Forward direction (downstream-first make-before-break: egress -> ingress)
                for dpid, _in_port, out_port in reversed(hops):
                    if self._send_of13_flow_add(
                        dpid, self.ETH_TYPE_IPV4, src_ip, dst_ip, out_port, self.FLOW_PRIORITY_DATA
                    ):
                        mod_count += 1
                    if self._send_of13_flow_add(
                        dpid, self.ETH_TYPE_ARP, src_ip, dst_ip, out_port, self.FLOW_PRIORITY_ARP
                    ):
                        mod_count += 1

                # Reverse direction (downstream-first for dst->src: ingress -> egress)
                for dpid, in_port, _out_port in hops:
                    if self._send_of13_flow_add(
                        dpid, self.ETH_TYPE_IPV4, dst_ip, src_ip, in_port, self.FLOW_PRIORITY_DATA
                    ):
                        mod_count += 1
                    if self._send_of13_flow_add(
                        dpid, self.ETH_TYPE_ARP, dst_ip, src_ip, in_port, self.FLOW_PRIORITY_ARP
                    ):
                        mod_count += 1

                # Prune obsolete transit switches from previous path
                if old_path:
                    for dpid in sorted(set(old_path) - set(path)):
                        mod_count += self._send_of13_flow_delete(dpid, src_ip, dst_ip)
                        mod_count += self._send_of13_flow_delete(dpid, dst_ip, src_ip)

            return mod_count

    def handle_reroute_callback(
        self,
        old_path: List[int],
        new_path: List[int],
        decision: Dict[str, Any],
    ) -> float:
        """NorthboundRESTServer reroute hook returning OpenFlow 1.3 rule-push duration (ms)."""
        t0 = time.perf_counter()
        mods = self.install_bidirectional_path(new_path, old_path=old_path)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "OF1.3 reroute %s -> %s (%s): %d flow_mods in %.3f ms",
            old_path,
            new_path,
            PATH_NAMES.get(tuple(new_path), new_path),
            mods,
            elapsed_ms,
        )
        return elapsed_ms

    def stop(self) -> None:
        self.rest_server.stop()


if OSKEN_AVAILABLE and app_manager is not None:

    class SintraOSKenController(app_manager.OSKenApp):  # type: ignore[misc]
        """Runnable OS-Ken OpenFlow 1.3 application wrapping SintraOpenFlow13Adapter."""

        OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.adapter = SintraOpenFlow13Adapter(
                rest_host="127.0.0.1",
                rest_port=8080,
                policy="sintra",
                cooldown=5.0,
                start_rest=True,
            )

        @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
        def switch_features_handler(self, ev: Any) -> None:
            self.adapter.register_datapath(ev.msg.datapath)

        @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER])
        def state_change_handler(self, ev: Any) -> None:
            if ev.datapath and ev.datapath.id is not None:
                self.adapter.register_datapath(ev.datapath)
