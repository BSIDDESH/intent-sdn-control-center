import json
import time

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from os_ken.lib import hub
from os_ken.ofproto import ofproto_v1_3

# Topology facts (from topology.py)
#   s1 = fast core, s2 = slow core
#   s3..s6 = edge switches: ports 1,2 = hosts, port 3 = link to s1, port 4 = link to s2
#   a core switch uses port (edge_dpid - 2) to reach each edge switch
#   h1,h2 -> s3 ; h3,h4 -> s4 ; h5,h6 -> s5 ; h7,h8 -> s6

CORE_PORT_ON_EDGE = {1: 3, 2: 4}     # core dpid -> port on the edge switch that faces it
BASE_PRIORITY = 10                   # default routes (all traffic via s1)
FLOW_PRIORITY = 20                   # per-flow routes installed through the REST API
BLOCK_PRIORITY = 30                  # block (drop) rules always win over routes


def edge_of(host):
    return 3 + (host - 1) // 2


def host_port(host):
    return 1 + (host - 1) % 2


def mac(host):
    return "00:00:00:00:00:%02x" % host


def hops(src, dst, core):
    """List of (switch dpid, output port) a packet from h<src> to h<dst> passes through."""
    se, de = edge_of(src), edge_of(dst)
    if se == de:
        return [(se, host_port(dst))]
    return [(se, CORE_PORT_ON_EDGE[core]), (core, de - 2), (de, host_port(dst))]


LINK_MBPS = 10
POLL_SECONDS = 2


def build_links():
    """Every link of the network (same wiring as topology.py), with capacity and delay."""
    links = []
    for h in range(1, 9):                                   # host <-> edge switch
        links.append({"a": "h%d" % h, "a_port": 0, "b": "s%d" % edge_of(h), "b_port": host_port(h),
                      "bw_mbps": LINK_MBPS, "delay_ms": 0})
    for e in (3, 4, 5, 6):                                  # edge switch <-> core switches
        links.append({"a": "s1", "a_port": e - 2, "b": "s%d" % e, "b_port": 3, "bw_mbps": LINK_MBPS, "delay_ms": 2})
        links.append({"a": "s2", "a_port": e - 2, "b": "s%d" % e, "b_port": 4, "bw_mbps": LINK_MBPS, "delay_ms": 10})
    return links


LINKS = build_links()

# (switch dpid, port number) -> name of the link that port belongs to, like 's1-s5'
PORT_TO_LINK = {}
LINK_ENDPOINTS = {}
for _l in LINKS:
    _name = "%s-%s" % (_l["a"], _l["b"])
    _endpoints = []

    if _l["a"].startswith("s"):
        _endpoint = (int(_l["a"][1:]), _l["a_port"])
        PORT_TO_LINK[_endpoint] = _name
        _endpoints.append(_endpoint)

    if _l["b"].startswith("s"):
        _endpoint = (int(_l["b"][1:]), _l["b_port"])
        PORT_TO_LINK[_endpoint] = _name
        _endpoints.append(_endpoint)

    LINK_ENDPOINTS[_name] = tuple(_endpoints)


class PathController(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dps = {}        # dpid -> datapath object of each connected switch
        self.paths = {}      # (src, dst) -> core switch currently used (1 or 2)
        self.resilience_paths = {}  # approved resilience paths and their failover state
        self.blocks = set()  # (src, dst) pairs whose traffic is dropped
        self.link_events = []     # link up / down events reported by the switches
        self.down_links = set()  # links currently reported as down
        self.known_links = set()  # links with established physical state
        self.port_down = {}       # (switch dpid, port) -> latest reported down state
        self.counters = {}   # (dpid, port) -> last byte counters {"t","tx","rx"}
        self.rates = {}      # (dpid, port) -> {"tx_mbps","rx_mbps"} measured between two polls
        hub.spawn(self.poll_loop)
        # tiny web server so other programs (backend, dashboard) can control the network
        hub.spawn(hub.WSGIServer(("127.0.0.1", 8080), self.web_app).serve_forever)
        self.logger.info("REST API listening on http://127.0.0.1:8080")

    # ---- switches connecting -------------------------------------------------
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_connected(self, ev):
        dp = ev.msg.datapath
        self.dps[dp.id] = dp
        self.logger.info("Switch connected: dpid=%s (%d/6)", dp.id, len(self.dps))

        # Discover the current state of this switch's ports.
        dp.send_msg(dp.ofproto_parser.OFPPortDescStatsRequest(dp, 0))
        # default routes: every destination reachable through the fast core s1
        for src in range(1, 9):
            for dst in range(1, 9):
                if src != dst:
                    for dpid, port in hops(src, dst, 1):
                        if dpid == dp.id:
                            self.add_flow(dp, None, mac(dst), port, BASE_PRIORITY)
        # re-install per-flow paths chosen earlier (a restarted switch forgets its rules)
        for (a, b), core in self.paths.items():
            for dpid, port in hops(a, b, core):
                if dpid == dp.id:
                    self.add_flow(dp, mac(a), mac(b), port, FLOW_PRIORITY)
        for a, b in self.blocks:                       # and the block rules
            if edge_of(a) == dp.id:
                self.add_drop(dp, mac(a), mac(b))

    # ---- link up / down events ----------------------------------------------
    def record_port_state(self, dp, desc):
        """Record one switch port and update its physical link state."""
        endpoint = (dp.id, desc.port_no)
        link = PORT_TO_LINK.get(endpoint)

        if link is None:
            return

        o = dp.ofproto
        endpoint_down = (
            bool(desc.state & o.OFPPS_LINK_DOWN)
            or bool(desc.config & o.OFPPC_PORT_DOWN)
        )
        self.port_down[endpoint] = endpoint_down

        endpoints = LINK_ENDPOINTS[link]

        if any(self.port_down.get(ep) is True for ep in endpoints):
            link_down = True
            self.known_links.add(link)
        elif all(ep in self.port_down for ep in endpoints):
            link_down = False
            self.known_links.add(link)
        else:
            self.known_links.discard(link)
            return

        was_down = link in self.down_links
        if link_down == was_down:
            return

        if link_down:
            self.down_links.add(link)
        else:
            self.down_links.discard(link)

        event = {
            "time": time.time(),
            "kind": "link_down" if link_down else "link_up",
            "link": link,
            "switch": "s%d" % dp.id,
            "port": desc.port_no
        }
        self.link_events.append(event)
        del self.link_events[:-200]

        self.logger.info(
            "%s: %s (reported by s%d port %d)",
            event["kind"].upper(), link, dp.id, desc.port_no
        )

        if link_down:
            self.handle_resilience_link_failure(link)
        else:
            self.handle_resilience_link_recovery(link)

    @set_ev_cls(ofp_event.EventOFPPortDescStatsReply, MAIN_DISPATCHER)
    def port_desc_reply(self, ev):
        """Initialize port state from the switch's port-description reply."""
        dp = ev.msg.datapath

        for desc in ev.msg.body:
            self.record_port_state(dp, desc)

        self.logger.info(
            "Port discovery: s%d, %d ports received",
            dp.id, len(ev.msg.body)
        )

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def port_status(self, ev):
        """Track physical link changes after initial discovery."""
        msg = ev.msg

        if msg.reason != msg.datapath.ofproto.OFPPR_MODIFY:
            return

        self.record_port_state(msg.datapath, msg.desc)

    # ---- traffic statistics -------------------------------------------------
    def poll_loop(self):
        """Every few seconds ask every switch for its port byte counters."""
        while True:
            for dp in list(self.dps.values()):
                p, o = dp.ofproto_parser, dp.ofproto
                dp.send_msg(p.OFPPortStatsRequest(dp, 0, o.OFPP_ANY))
            hub.sleep(POLL_SECONDS)

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats_reply(self, ev):
        dpid, now = ev.msg.datapath.id, time.time()
        for st in ev.msg.body:
            if st.port_no > 0xffffff00:        # skip the special LOCAL port
                continue
            key, last = (dpid, st.port_no), self.counters.get((dpid, st.port_no))
            if last and now > last["t"]:
                dt = now - last["t"]
                self.rates[key] = {"tx_mbps": max(0, st.tx_bytes - last["tx"]) * 8 / dt / 1e6,
                                   "rx_mbps": max(0, st.rx_bytes - last["rx"]) * 8 / dt / 1e6}
            self.counters[key] = {"t": now, "tx": st.tx_bytes, "rx": st.rx_bytes}

    def rate(self, name, port, kind):
        """Measured Mbps at switch <name> (like 's3') port <port>; kind = 'tx' or 'rx'."""
        return round(self.rates.get((int(name[1:]), port), {}).get(kind + "_mbps", 0.0), 3)

    def link_stats(self):
        out = []
        for l in LINKS:
            if l["a"].startswith("h"):               # host link: use the switch side of the cable
                a_to_b = self.rate(l["b"], l["b_port"], "rx")
                b_to_a = self.rate(l["b"], l["b_port"], "tx")
            else:
                a_to_b = self.rate(l["a"], l["a_port"], "tx")
                b_to_a = self.rate(l["b"], l["b_port"], "tx")
            out.append({"link": "%s-%s" % (l["a"], l["b"]), "a_to_b_mbps": a_to_b, "b_to_a_mbps": b_to_a,
                        "capacity_mbps": l["bw_mbps"],
                        "utilization_pct": round(max(a_to_b, b_to_a) / l["bw_mbps"] * 100, 1)})
        return out

    def topology(self):
        hosts = [{"name": "h%d" % h, "ip": "10.0.0.%d" % h, "mac": mac(h),
                  "switch": "s%d" % edge_of(h), "port": host_port(h)} for h in range(1, 9)]
        return {"switches": ["s%d" % i for i in range(1, 7)], "hosts": hosts, "links": LINKS,
                "switches_connected": sorted(self.dps)}

    # ---- OpenFlow helpers ----------------------------------------------------
    def add_flow(self, dp, src_mac, dst_mac, out_port, priority):
        p, o = dp.ofproto_parser, dp.ofproto
        fields = {"eth_dst": dst_mac}
        if src_mac:
            fields["eth_src"] = src_mac
        match = p.OFPMatch(**fields)
        inst = [p.OFPInstructionActions(o.OFPIT_APPLY_ACTIONS, [p.OFPActionOutput(out_port)])]
        dp.send_msg(p.OFPFlowMod(datapath=dp, priority=priority, match=match, instructions=inst))

    def delete_flow(self, dp, src_mac, dst_mac, priority):
        p, o = dp.ofproto_parser, dp.ofproto
        match = p.OFPMatch(eth_src=src_mac, eth_dst=dst_mac)
        dp.send_msg(p.OFPFlowMod(datapath=dp, command=o.OFPFC_DELETE_STRICT, priority=priority,
                                 match=match, out_port=o.OFPP_ANY, out_group=o.OFPG_ANY))

    def add_drop(self, dp, src_mac, dst_mac):
        """A rule with no actions = the switch silently drops matching packets."""
        p = dp.ofproto_parser
        match = p.OFPMatch(eth_src=src_mac, eth_dst=dst_mac)
        dp.send_msg(p.OFPFlowMod(datapath=dp, priority=BLOCK_PRIORITY, match=match, instructions=[]))

    def path_availability(self, src, dst, core):
        """Check switch connectivity and known physical-link failures in both directions."""
        if core not in (1, 2) or not (1 <= src <= 8) or not (1 <= dst <= 8) or src == dst:
            raise ValueError("need src and dst in 1..8 (different) and core 1 or 2")

        required_switches = set()
        required_links = set()

        for a, b in ((src, dst), (dst, src)):
            for dpid, port in hops(a, b, core):
                required_switches.add(dpid)
                link = PORT_TO_LINK.get((dpid, port))
                if link is None:
                    return {
                        "available": False,
                        "reason": "unknown link mapping for s%d port %d" % (dpid, port)
                    }
                required_links.add(link)

        missing_switches = sorted(required_switches - set(self.dps))
        if missing_switches:
            return {
                "available": False,
                "reason": "switches not connected: %s" % missing_switches
            }

        failed_links = sorted(required_links & self.down_links)
        if failed_links:
            return {
                "available": False,
                "reason": "links down: %s" % failed_links
            }

        unknown_links = sorted(required_links - self.known_links)
        if unknown_links:
            return {
                "available": False,
                "reason": "link state unknown: %s" % unknown_links
            }

        return {
            "available": True,
            "checked_switches": sorted(required_switches),
            "checked_links": sorted(required_links)
        }

    def handle_resilience_link_failure(self, failed_link):
        """Handle failures affecting active paths or pending recovery proposals."""

        for key, record in list(self.resilience_paths.items()):
            status = record.get("status")
            src = record["src"]
            dst = record["dst"]
            active_core = record["active_core"]

            # A new failure may invalidate an already proposed recovery.
            if status == "recovery_pending":
                candidate_core = record.get("candidate_core")
                cores_to_check = {active_core}

                if candidate_core in (1, 2):
                    cores_to_check.add(candidate_core)

                affected_links = set()

                for core in cores_to_check:
                    for a, b in ((src, dst), (dst, src)):
                        for dpid, port in hops(a, b, core):
                            link = PORT_TO_LINK.get((dpid, port))
                            if link is not None:
                                affected_links.add(link)

                if failed_link in affected_links:
                    record["status"] = "degraded"
                    record["last_error"] = (
                        "Link failed while recovery was pending: %s"
                        % failed_link
                    )

                    record.pop("candidate_core", None)
                    record.pop("recovery_requested_at", None)
                    record.pop("recovery_reason", None)
                    record.pop("recovery_trigger_link", None)

                    self.logger.error(
                        "Pending recovery cancelled for h%d <-> h%d; "
                        "link %s failed",
                        src, dst, failed_link
                    )

                continue

            if status != "active":
                continue

            active_links = set()

            for a, b in ((src, dst), (dst, src)):
                for dpid, port in hops(a, b, active_core):
                    link = PORT_TO_LINK.get((dpid, port))
                    if link is not None:
                        active_links.add(link)

            if failed_link not in active_links:
                continue

            # Do not automatically fail back or switch repeatedly.
            if active_core != record["primary_core"]:
                record["status"] = "degraded"
                record["last_error"] = (
                    "Active backup path failed: %s" % failed_link
                )

                self.logger.error(
                    "Resilience degraded: h%d <-> h%d; backup link %s failed",
                    src, dst, failed_link
                )
                continue

            backup_core = record["backup_core"]
            backup_status = self.path_availability(src, dst, backup_core)

            if not backup_status["available"]:
                record["status"] = "degraded"
                record["last_error"] = (
                    "Backup path unavailable: %s"
                    % backup_status.get("reason", "unknown reason")
                )

                self.logger.error(
                    "Failover unavailable for h%d <-> h%d: %s",
                    src, dst, record["last_error"]
                )
                continue

            try:
                self.install_path(src, dst, backup_core)
            except Exception as exc:
                record["status"] = "degraded"
                record["last_error"] = str(exc)

                self.logger.exception(
                    "Failover installation failed for h%d <-> h%d",
                    src, dst
                )
                continue

            record["active_core"] = backup_core
            record["status"] = "active"
            record["failover_count"] += 1
            record["last_failover_link"] = failed_link
            record["last_failover_time"] = time.time()
            record.pop("last_error", None)

            event = {
                "time": time.time(),
                "kind": "failover",
                "src": src,
                "dst": dst,
                "from_core": active_core,
                "to_core": backup_core,
                "failed_link": failed_link,
                "approval_id": record["approval_id"]
            }

            self.link_events.append(event)
            del self.link_events[:-200]

            self.logger.warning(
                "AUTOMATIC FAILOVER: h%d <-> h%d, s%d -> s%d, failed link %s",
                src, dst, active_core, backup_core, failed_link
            )

    def handle_resilience_link_recovery(self, restored_link):
        """Propose recovery after a link is restored; never switch without approval."""
        for key, record in list(self.resilience_paths.items()):
            if record.get("status") not in ("active", "degraded"):
                continue

            src = record["src"]
            dst = record["dst"]
            active_core = record["active_core"]

            primary_core = record["primary_core"]
            backup_core = record["backup_core"]

            primary = self.path_availability(src, dst, primary_core)
            backup = self.path_availability(src, dst, backup_core)
            current = self.path_availability(src, dst, active_core)

            candidate = None
            reason = None

            # Prefer the restored primary route after an automatic failover.
            if active_core != primary_core and primary["available"]:
                candidate = primary_core
                reason = "Primary path is available again"

            # If the active route itself recovered, approval can clear degraded state.
            elif current["available"]:
                if record.get("status") == "degraded":
                    candidate = active_core
                    reason = "Previously degraded active path is available again"

            # If the active backup is still unavailable, propose it when restored.
            elif backup["available"]:
                candidate = backup_core
                reason = "Backup path is available again"

            if candidate is None:
                continue

            # Only create a proposal when the restored link belongs to
            # the candidate route in at least one traffic direction.
            candidate_links = set()
            for a, b in ((src, dst), (dst, src)):
                for dpid, port in hops(a, b, candidate):
                    candidate_link = PORT_TO_LINK.get((dpid, port))
                    if candidate_link is not None:
                        candidate_links.add(candidate_link)

            if restored_link not in candidate_links:
                continue

            record["status"] = "recovery_pending"
            record.pop("last_error", None)
            record["candidate_core"] = candidate
            record["recovery_requested_at"] = time.time()
            record["recovery_reason"] = reason
            record["recovery_trigger_link"] = restored_link

            event = {
                "time": time.time(),
                "kind": "recovery_pending",
                "src": src,
                "dst": dst,
                "active_core": active_core,
                "candidate_core": candidate,
                "restored_link": restored_link,
                "approval_id": record["approval_id"]
            }
            self.link_events.append(event)
            del self.link_events[:-200]

            self.logger.warning(
                "RECOVERY PENDING: h%d <-> h%d, candidate core s%d; approval required",
                src, dst, candidate
            )

    def approve_resilience_recovery(self, src, dst, approval_id):
        """Install a proposed recovery route only after explicit approval."""
        if not (1 <= src <= 8 and 1 <= dst <= 8) or src == dst:
            raise ValueError("src and dst must be different hosts in 1..8")

        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("approval_id is required")

        key = tuple(sorted((src, dst)))
        record = self.resilience_paths.get(key)

        if record is None:
            raise ValueError("no registered resilience path for these hosts")

        if record.get("status") != "recovery_pending":
            raise ValueError("this resilience path has no pending recovery")

        if approval_id.strip() != record["approval_id"]:
            raise ValueError("approval_id does not match the registered path")

        candidate = record.get("candidate_core")
        if candidate not in (1, 2):
            raise ValueError("pending recovery has no valid candidate core")

        availability = self.path_availability(src, dst, candidate)
        if not availability["available"]:
            raise RuntimeError(
                "recovery candidate is no longer available: %s"
                % availability.get("reason", "unknown reason")
            )

        previous_core = record["active_core"]

        # install_path validates availability again and installs both directions.
        result = self.install_path(src, dst, candidate)

        record["active_core"] = candidate
        record["status"] = "active"
        record.pop("candidate_core", None)
        record.pop("recovery_requested_at", None)
        record.pop("recovery_reason", None)
        record.pop("recovery_trigger_link", None)
        record.pop("last_error", None)
        record["last_recovery_time"] = time.time()

        event = {
            "time": time.time(),
            "kind": "recovery_approved",
            "src": src,
            "dst": dst,
            "from_core": previous_core,
            "to_core": candidate,
            "approval_id": record["approval_id"]
        }
        self.link_events.append(event)
        del self.link_events[:-200]

        self.logger.warning(
            "RECOVERY APPROVED: h%d <-> h%d, s%d -> s%d",
            src, dst, previous_core, candidate
        )

        return {"ok": True, "result": result, "resilience": dict(record)}

    def register_resilience_path(self, src, dst, primary_core, backup_core, approval_id):
        """Register an explicitly approved primary/backup path pair."""
        if not (1 <= src <= 8 and 1 <= dst <= 8) or src == dst:
            raise ValueError("src and dst must be different hosts in 1..8")

        if primary_core not in (1, 2) or backup_core not in (1, 2):
            raise ValueError("cores must be 1 or 2")

        if primary_core == backup_core:
            raise ValueError("primary and backup cores must be different")

        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("approval_id is required")

        key = tuple(sorted((src, dst)))

        if key in self.resilience_paths:
            raise ValueError("resilience path is already registered")

        for a, b in ((src, dst), (dst, src)):
            if self.paths.get((a, b)) != primary_core:
                raise RuntimeError(
                    "primary path must already be installed in both directions"
                )

        primary_status = self.path_availability(src, dst, primary_core)
        if not primary_status["available"]:
            raise RuntimeError(
                "primary path unavailable: %s" % primary_status.get("reason")
            )

        backup_status = self.path_availability(src, dst, backup_core)
        if not backup_status["available"]:
            raise RuntimeError(
                "backup path unavailable: %s" % backup_status.get("reason")
            )

        record = {
            "src": src,
            "dst": dst,
            "primary_core": primary_core,
            "backup_core": backup_core,
            "active_core": primary_core,
            "status": "active",
            "approval_id": approval_id.strip(),
            "failover_count": 0
        }

        self.resilience_paths[key] = record
        self.logger.info(
            "Resilience registered: h%d <-> h%d, primary=s%d, backup=s%d",
            src, dst, primary_core, backup_core
        )

        return dict(record)

    # ---- what the REST API calls ---------------------------------------------
    def install_path(self, src, dst, core):
        """Send traffic h<src> -> h<dst> (and back) through core switch <core> (1 or 2)."""
        if core not in (1, 2) or not (1 <= src <= 8) or not (1 <= dst <= 8) or src == dst:
            raise ValueError("need src and dst in 1..8 (different) and core 1 or 2")

        availability = self.path_availability(src, dst, core)
        if not availability["available"]:
            raise RuntimeError(
                "path unavailable: %s" % availability.get("reason")
            )

        needed = {d for a, b in ((src, dst), (dst, src)) for d, _ in hops(a, b, core)}
        missing = sorted(needed - set(self.dps))
        if missing:
            raise RuntimeError("switches not connected: %s" % missing)
        for a, b in ((src, dst), (dst, src)):
            old = self.paths.get((a, b))
            if old is not None and old != core:          # remove rules of the old path
                for dpid, _ in hops(a, b, old):
                    self.delete_flow(self.dps[dpid], mac(a), mac(b), FLOW_PRIORITY)
            for dpid, port in hops(a, b, core):
                self.add_flow(self.dps[dpid], mac(a), mac(b), port, FLOW_PRIORITY)
            self.paths[(a, b)] = core
        self.logger.info("Path h%d <-> h%d now goes through s%d", src, dst, core)
        return {"src": src, "dst": dst, "core": core}

    def set_block(self, src, dst, enable, both=False):
        """Drop (or allow again) traffic h<src> -> h<dst> at the first switch it meets."""
        if not (1 <= src <= 8) or not (1 <= dst <= 8) or src == dst:
            raise ValueError("need src and dst in 1..8 (different)")
        pairs = [(src, dst)] + ([(dst, src)] if both else [])
        missing = sorted({edge_of(a) for a, _ in pairs} - set(self.dps))
        if missing:
            raise RuntimeError("switches not connected: %s" % missing)
        for a, b in pairs:
            dp = self.dps[edge_of(a)]
            if enable:
                self.add_drop(dp, mac(a), mac(b))
                self.blocks.add((a, b))
            else:
                self.delete_flow(dp, mac(a), mac(b), BLOCK_PRIORITY)
                self.blocks.discard((a, b))
        self.logger.info("%s h%d -> h%d%s", "BLOCKED" if enable else "UNBLOCKED", src, dst,
                         " (both directions)" if both else "")
        return {"src": src, "dst": dst, "blocked": enable, "both": both}

    # ---- tiny REST API (plain WSGI) -------------------------------------------
    @staticmethod
    def reply(start_response, obj, status="200 OK"):
        body = (json.dumps(obj) + "\n").encode("utf-8")
        start_response(status, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
        return [body]

    def web_app(self, environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        try:
            if method == "GET" and path == "/paths":
                paths = ["h%d->h%d via s%d" % (a, b, c) for (a, b), c in sorted(self.paths.items())]
                return self.reply(start_response, {"switches_connected": sorted(self.dps), "paths": paths})
            if method == "GET" and path == "/path/availability":
                from urllib.parse import parse_qs
                query = parse_qs(environ.get("QUERY_STRING", ""))
                src = int(query["src"][0])
                dst = int(query["dst"][0])
                core = int(query["core"][0])
                result = self.path_availability(src, dst, core)
                return self.reply(start_response, result)
            if method == "GET" and path == "/topology":
                return self.reply(start_response, self.topology())
            if method == "GET" and path == "/stats":
                return self.reply(start_response, {"time": time.time(), "poll_seconds": POLL_SECONDS,
                                                    "links": self.link_stats()})
            if method == "GET" and path == "/events":
                return self.reply(start_response, {"now": time.time(), "events": self.link_events[-50:]})
            if method == "GET" and path == "/links/status":
                down_links = sorted(self.down_links)
                known_links = sorted(self.known_links)
                unknown_links = sorted(set(LINK_ENDPOINTS) - self.known_links - self.down_links)
                return self.reply(start_response, {
                    "time": time.time(),
                    "total": len(LINK_ENDPOINTS),
                    "known_count": len(known_links),
                    "down_count": len(down_links),
                    "unknown_count": len(unknown_links),
                    "known_links": known_links,
                    "down_links": down_links,
                    "unknown_links": unknown_links
                })
            if method == "GET" and path == "/blocks":
                return self.reply(start_response, {"blocked": ["h%d->h%d" % (a, b) for a, b in sorted(self.blocks)]})
            if method == "POST" and path == "/block":
                size = int(environ.get("CONTENT_LENGTH") or 0)
                data = json.loads(environ["wsgi.input"].read(size))
                if data.get("action") not in ("block", "unblock"):
                    raise ValueError("action must be 'block' or 'unblock'")
                result = self.set_block(int(data["src"]), int(data["dst"]), data["action"] == "block",
                                        bool(data.get("both", False)))
                return self.reply(start_response, {"ok": True, "result": result})
            if method == "GET" and path == "/resilience/status":
                return self.reply(start_response, {
                    "resilience_paths": list(self.resilience_paths.values())
                })
            if method == "POST" and path == "/resilience/register":
                size = int(environ.get("CONTENT_LENGTH") or 0)
                data = json.loads(environ["wsgi.input"].read(size))
                result = self.register_resilience_path(
                    int(data["src"]),
                    int(data["dst"]),
                    int(data["primary_core"]),
                    int(data["backup_core"]),
                    data["approval_id"]
                )
                return self.reply(start_response, {"ok": True, "result": result})
            if method == "POST" and path == "/resilience/approve-recovery":
                size = int(environ.get("CONTENT_LENGTH") or 0)
                data = json.loads(environ["wsgi.input"].read(size))
                result = self.approve_resilience_recovery(
                    int(data["src"]),
                    int(data["dst"]),
                    data["approval_id"]
                )
                return self.reply(start_response, {"ok": True, "result": result})
            if method == "POST" and path == "/install_path":
                size = int(environ.get("CONTENT_LENGTH") or 0)
                data = json.loads(environ["wsgi.input"].read(size))
                result = self.install_path(int(data["src"]), int(data["dst"]), int(data["core"]))
                return self.reply(start_response, {"ok": True, "result": result})
            return self.reply(start_response, {"ok": False, "error": "not found"}, "404 Not Found")
        except RuntimeError as e:
            return self.reply(start_response, {"ok": False, "error": str(e)}, "503 Service Unavailable")
        except (ValueError, KeyError, TypeError) as e:
            return self.reply(start_response, {"ok": False, "error": "bad request: %s" % e}, "400 Bad Request")
