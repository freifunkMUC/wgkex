 # Parker

This contains some information and explanations specific to running wgkex for [Parker](https://www.freifunk-bs.de/parker.html)-style Freifunk networks.

## Features

- API-compatible with Parker nodes as per Freifunk Braunschweig firmware (caveat: only 464XLAT mode works)
- 464XLAT support
- Supports a PoP concept, configures one concentrator tunnel per PoP
- Concentrators selected dynamically, but existing concentrators reused unless over treshold (see [Design Considerations](#design-considerations))
- NetBox as IPAM backend to allocate node prefixes (by pubkey) and store additional data
- Optional multi-site active/standby (see [Multi-site active/standby](#multi-site-activestandby))


## Configuration

For Parker the following configuration items are relevant in addition to the default options, see the `wgkex.yaml.example` for explanations:

- `workers` map (including `pop` key)
- `sticky_worker_tolerance`
- `broker_signing_key`
- `parker` section (optional: `sites`, `route_gate`, `ipam_cache`, `pgw_selection`, `captive_portal_urls`)
- `peer_cleanup` section (`parker_stale_timeout`, `initial_handshake_grace`; the older `cleanup` section is still
  accepted as an alias)
- `netbox` section

Parker uses the same broker protections as `/api/v2`: the key blocklist (`403`), rate limiting, `trusted_proxies` and
`log_client_ip`, and the `wgkex_broker_key_exchange_requests{api="v3"}` and `wgkex_broker_assignments{domain="parker"}`
metrics. Unlike v1/v2, rate limited v3 requests are answered with `429`, since Parker nodes have no older API to fall
back to and simply retry after `retry_interval`. See [`openapi.yaml`](openapi.yaml) for the request and response
format.

## Interaction with the other worker features

A Parker worker serves the single `wg-nodes` interface and no domains, so:

- **MQTT:** the broker publishes a node's peer only to the concentrators chosen for it (`parker/wireguard/{worker}`,
  QoS 1), and sends the same message with `"Remove": true` to concentrators the node was moved away from. Workers also
  still accept messages addressed to `all`.
- **Drain mode:** works like for the other workers (`SIGUSR1`/`SIGUSR2` or the drain file). A draining concentrator
  (status `2`) is neither chosen nor kept as a sticky concentrator, unless all concentrators of the PoP are draining.
  Nodes move away from it on their next config request.
- **Rebalancing** (`load_balancing.rebalancing`) is not used for Parker workers, they get no rebalance hints. Load is
  balanced by the concentrator selection on every config request instead.
- **Stale peer cleanup:** Parker peers use `peer_cleanup.parker_stale_timeout` and `initial_handshake_grace` (see
  below). The key allowlist also protects Parker peers from the cleanup.
- **Netlink:** Parker uses the same long-lived netlink handles as the other workers.


## Design considerations

### Offline peer cleanup

The Parker worker defaults to a 300-second stale-handshake timeout and a
600-second initial-handshake grace. The stale timeout accommodates the default
120-second config retry and 180-second WireGuard tunnel timeout. Zero or missing
handshake timestamps mean that a peer has never handshaked; they do not cause
immediate deletion. Accepted queue updates refresh an in-memory, bounded
provisioning tracker, and cleanup serializes only with updates for the same
public key or assigned prefix.

WireGuard does not expose peer creation time. After a worker restart, every
untracked never-handshaked peer therefore receives one grace period from worker
startup. Truly abandoned peers are removed on a later sweep rather than retained
forever. The tracker retains at most 65,536 peer timestamps; if that bound is
reached before entries age out, new provisioning fails explicitly rather than
dropping grace state and risking premature cleanup.

For a stale Parker peer, cleanup removes the selected assigned-prefix route
before removing the WireGuard peer. If another current peer owns the prefix, its
route is preserved. A real route or peer failure is reported and retried on the
next sweep; already-absent state is treated as idempotent.

When an accepted queue update reassigns a peer, the worker locks both the old
and new prefixes, installs the new peer state and route, then removes the old
route. `Range6` must match the configured Parker IPv6 allocation prefix length.
If old-route deletion fails after reassignment, the bounded worker-side tracker
retries it on cleanup sweeps after checking that no current peer owns it. This
prevents cleanup from preserving a route that the peer immediately abandons.

### Concentrator selection

Parker nodes call the config endpoint every `retry_interval` (default: 120s), regardless of whether they currently have connectivity or not.
Additionally, after a config change, they are offline for ~80s (two sleeps in noderoute.lua, 60s + 20s).
Nodes change active tunnel (from the current configuration) after the WireGuard handshakre times out (180s).

The retry interval can't be set too short, as otherwise it causes considerable load and "balance" issues, and possibly more frequent outages due to changed selected concentrators.
It can't be set too high because otherwise a node stays offline a long time when all its current gateways happen to go offline. It might also delay connectivity after reboot.

To reduce the amount of times that the selected concentrators change for a node, there is a stickyness feature. On every request, the selected concentrators are saved in the IPAM alongside the Prefix information. On following requests, we first consider the stored concentrators, and only when a concentrator is more than `sticky_worker_tolerance`% peers over its calculated target, a node is redirected to a new concentrator with the most free capacity ("missing peers").

To make the peer counting work, newly selected concentrators are counted as pending assignments until the concentrator's metrics include them (same as with non-Parker /api/v2, see `load_balancing.pending_assignment_*`).
This is only done when a concentrator has changed compared to the previous value stored in the IPAM, so we don't inflate the peer counts when a node won't actually create a new connection.

**Possible improvements:**
- Nodes send an indication whether they are currently offline or online. Then, interpolation could be further improved by bumping peer count if it was offline even if by chance the same concentrators have been selected, and decreasing peer count of the old gateway if it was online
- Nodes do active connectivity checks across the active or even both tunnels, e.g. every 10s:
  - Quicker switchover to backup tunnels
  - Immediately fetch config when all tunnels are inactive. This would also allow increasing `retry_interval` a lot
- Share Parker pending assignments between broker instances, like `load_balancing.share_pending_assignments` does for /api/v2


### Multi-site active/standby

Each site (for example MUC and VIE) has its own IPv6 parent prefix and its own concentrator tunnel. A node gets one prefix per site.

Broker:
- Each node gets all sites in the `sites` field and the `primary_site` field. The broker adds the peer to all online pgws of each site. One pgw per site is `preferred`. The broker selects it per site (see [Preferred pgw of a site](#preferred-pgw-of-a-site)).
- The broker selects the primary site of a node in this order:
  1. The site in the optional `preferred_site` query parameter, if that site has capacity.
  2. The stored primary site of the node (sticky), if it still has capacity.
  3. The site with the lowest load (nodes with this primary site / `weight`) that has capacity. With equal weights, the nodes spread equally.
- A site has capacity when it has fewer nodes than `capacity` (no limit when not set). A preferred site and a new site must also have an online pgw.
- For the primary site, a pgw counts as online only with recent metrics (`load_balancing.metrics_max_age`), unless no pgw of any site has them. The status alone can be stale when a pgw goes offline together with its MQTT node. The `sites` field still lists such a pgw.
- When the stored site has no online pgw, the node gets another site for this response only. The broker does not store this site. When the stored site is online again, the next `/config` call gives the stored site again.
- The IPAM stores the primary site with the prefix of the node (`"primary": true`). With NetBox, each broker counts the nodes per site in its IPAM cache (see [IPAM cache](#ipam-cache)).

Preferred pgw of a site:
- A healthy pgw is online, has fresh metrics and does not drain. The load is the connected peers plus pending assignments, compared to the weighted target in the site.
- The broker selects the preferred pgw in this order:
  0. The pgw of a confirmed switch, during the switch hold (see [Switch](#switch)). It must be online and must not drain.
  1. The healthy pgw of the site with a fresh handshake event of the node (within `route_gate.handshake_max_age`).
  2. The healthy stored preferred pgw of the site.
  3. The healthy pgw with the lowest load. This is a new placement, or a failover when the pgw of the node is not healthy. A failover has no rate limit and, except for the [offline grace](#offline-grace), no delay.
- A small load difference does not move a node. Before, the node moved each time that two pgws had almost the same load, and its tunnel flapped between them.
- The broker moves a node for load only when its pgw has more than `max(rebalance_min_excess, rebalance_tolerance * target)` peers above its target, and only to a pgw below its target. It moves at most `rebalance_max_moves` nodes per site in each `rebalance_window`. It moves standby-site tunnels first. A primary-site tunnel moves only after the pgw was overloaded for a full window without a standby move. A node with a fresh handshake does not move.
- The counter `wgkex_broker_pgw_selections{site,reason}` shows the reason of each selection: `switch_hold`, `offline_grace`, `handshake`, `stored`, `new`, `failover` or `rebalance`.

Worker:
- With `parker.route_gate`, a pgw installs the route to the prefix of a node only when the node has a fresh handshake (`handshake_max_age`) on this pgw. Thus only the active pgw attracts the return traffic. When the gate adds a route, the worker sends `parker/wireguard-worker/<worker>/handshake` with the public key and the handshake time.
- When the broker gets this event, it sends `Unroute` (with the handshake time) to the other pgws of the same site at once. They remove the route and keep the peer. A pgw keeps the route if it has a handshake that is newer than this time (the node moved back before the message arrived). The other sites are not changed.
- The gate installs the routes with the kernel metric `route_metric` (default 16). It must be lower than the metric of the routing daemon (BIRD default: 32). Then the local route wins at once over the iBGP route of the old pgw. With a higher metric, the new pgw sends the replies to the old pgw until the old pgw removes its route. The node then misses its probes, moves back, and the route flaps between the two pgws. The gate also replaces routes with another metric (for example 1024 from an older version) without a gap.

Switch:
- When a node moves to another pgw of a site, it calls `GET /api/v3/switch?pubkey=..&site=..&pgw=..`.
- The broker accepts the call only after a fresh handshake event of the node from the new pgw in this site (else `409`, the node tries again). It refuses a pgw that drains (`409`). Then it stores the new pgw as the preferred pgw of the site and sends `Unroute` to the other pgws of the site. If the broker cannot store the pgw, it sends `500` and no `Unroute`. They remove the route at once and keep the peer.
- If the old pgw does not get the `Unroute` (for example, it is offline), the old route ages out after `handshake_max_age`.
- Replies:
  - `200` `{"Message": "OK", "site": "<site>", "pgw": "<pgw>", "hold": <seconds>}`: the switch is stored. `pgw` is the reported pgw. The node retries until it gets `200` with its pgw.
  - `409`: no fresh handshake yet, or the pgw drains. Try again.
  - `400`: bad public key, unknown site, or the pgw is not in the site. Do not try again.
  - `500`: the broker could not store the switch. Try again.
- Switch hold: for `parker.pgw_selection.switch_hold` seconds (default 900, `0`: no hold), `/config` gives the reported pgw as the preferred pgw of the site. A handshake on another pgw or the load does not change it. A new switch call starts the hold again. The hold ends when the pgw goes offline (after the [offline grace](#offline-grace)) or drains (at once), and the normal failover applies. After the hold, the pgw stays because it is the stored preferred pgw.
- The broker sends the hold to the other brokers on `wireguard-broker/<broker>/ipam`. Brokers older than this change log an error for this message and ignore it.

#### Offline grace

A worker that loses its MQTT connection is offline for the broker, but its WireGuard tunnels still work. For `parker.pgw_selection.offline_grace` seconds (default 180, `0`: off) after the broker sees the pgw offline, `/config` still gives this pgw as the preferred pgw to the nodes that have it stored (or in a switch hold). If no other pgw of the site is online, the site also stays in the answer and stays the primary site of these nodes. The site has no load moves in this time.

- A tunnel that is really dead: a node with active probes moves to another pgw or site by itself. Its fresh handshake on another pgw or its reported switch wins at once over the grace. A node without probes gets another pgw of the site with its first `/config` call after the grace.
- No grace: the worker shut down (it publishes `-1` connected peers), it was draining, its metrics were already older than `metrics_max_age` (a last will that arrives late), or the broker started while the pgw was already offline.
- New nodes and nodes with another stored pgw do not get the offline pgw.
- Each broker measures the time itself. When one broker fails over first, the others follow, because they share the stored pgw.
- The time starts again when the pgw goes offline after it was online for at least `offline_grace`. A pgw that goes offline again sooner keeps the start time of its last outage, so a flapping pgw does not hold its nodes for ever. Set it longer than a worker needs to connect to MQTT again: up to 2 x `mqtt.keepalive` until the worker sees the dead connection, plus the time to connect to another MQTT server.
- The counter `wgkex_broker_pgw_selections{reason="offline_grace"}` and the log line `Keep <key> on offline pgw <pgw>` show the kept nodes.

### IPAM cache

With `ipam: netbox`, NetBox is not on the request path of known nodes. NetBox can be slow or down, and the brokers of all sites still answer.

```mermaid
flowchart LR
  node[Node] -->|/api/v3| broker[Broker: prefixes in memory]
  broker -->|unknown node| netbox[(NetBox)]
  broker -->|queued writes, sync every 60 s| netbox
  broker -->|new or changed prefix, QoS 1| emqx[EMQX]
  emqx --> other[Other brokers]
  broker --> snapshot[(Local snapshot)]
```

- At start, each broker reads all node prefixes of each site from NetBox into memory. It reads them again every `sync_interval` (60 s).
- A known node gets its answer from memory only.
- For an unknown node, the broker reads NetBox. If NetBox has no prefix for the node, the broker allocates one in NetBox.
- The broker sends each new or changed prefix to the other brokers (`wireguard-broker/<broker_id>/ipam`, QoS 1, not retained) and waits for the PUBACK before it answers. EMQX only forwards the message. NetBox stays the store.
- The broker writes changes to NetBox from a queue. When NetBox is down, the queue keeps the changes and the broker tries again.
- Each broker reserves `reserve` free prefixes per site in NetBox (description `{"reserved_by": "<broker_id>"}`). It uses them for new nodes only when NetBox is down. It reserves more when fewer than half are left. Set a stable `load_balancing.broker_id` for each broker.
- With `snapshot_dir`, the broker writes the prefixes, the reserved prefixes and the queue to `ipam-<site>.json`. At start, when NetBox is down, it uses this file.
- When two brokers give two prefixes to the same new node (for example, both while NetBox is down), the first write to NetBox keeps one prefix and removes the other. The broker with the removed prefix sends the kept prefix to the other brokers, and the node gets the kept prefix on its next `/config` call.

Prefix reclaim (`reclaim_days`, off by default):

- When the broker writes a node prefix to NetBox, it also writes `last_seen` in the JSON description. A node that calls `/config` refreshes it at most once per day.
- NetBox accepts at most 200 characters in a description. The broker writes compact JSON with one timestamp (`last_seen`). If NetBox refuses a write (HTTP 4xx), the broker keeps the write in the queue, tries it again at the next sync and does not mark NetBox as not available. So a node keeps a prefix from the reserved block, also after a broker restart (snapshot). The broker removes a queued entry only when its prefix is not in NetBox or belongs to another node. When NetBox has two prefixes for one node, it keeps the oldest one, and the brokers take it at the next sync.
- With `reclaim_days` > 0, the broker checks all node prefixes once per day (first 5 min after the start). It deletes the prefixes of a node in all sites when no site saw the node for `reclaim_days` days.
- A node that one site still sees keeps its prefixes in all sites.
- A prefix without `last_seen` gets `last_seen` = now and is not deleted.
- The broker deletes only prefixes with `"created_by": "wgkex"` and a `pubkey`. It does not delete reserved prefixes or prefixes from other tools.
- When NetBox fails for one site, the broker deletes nothing.
- With `reclaim_dry_run: true` (default), the broker only logs the counts.
- Enable it on one broker only.

Failure behavior:

| Failure | Behavior |
|---|---|
| NetBox down | Known nodes: from memory. New nodes: from the reserved prefixes. Writes: queued. |
| NetBox down at broker start | The broker uses the snapshot. Without a snapshot, it knows no nodes until NetBox is back. |
| EMQX down | The broker answers without the message. The other brokers learn the change at their next sync. |
| One broker down | The other brokers have all prefixes in memory. |

