/**
 * Finding the hub on the house LAN.
 *
 * This runs first, every time, before the cloud is even considered. That order
 * is the product: a 900 ms round trip to switch a bedroom light sends people
 * back to the wall switch, and once they go back they do not return. So the
 * question is never "is the cloud available", it is "is the hub in this house
 * reachable right now", and the cloud is what happens after that answer is no.
 *
 * WHY THERE IS NO mDNS HERE
 * -------------------------
 * The obvious implementation is `_veyviz._tcp.local` over multicast DNS. It is
 * not used, for a reason worth recording rather than rediscovering:
 *
 * * mDNS in React Native needs a native module (`react-native-zeroconf` or
 *   equivalent). A native module cannot run under `npx jest` on a CI box, so
 *   the *one* piece of code that decides whether the app takes the fast path
 *   would be the one piece with no test.
 * * Indian consumer routers are the worst case for multicast. Client isolation
 *   is on by default on several ISP-supplied units, IGMP snooping drops
 *   multicast on others, and 2.4/5 GHz band steering separates the phone from
 *   the hub on a third set. A discovery mechanism that fails on a meaningful
 *   fraction of the installed base fails into the cloud path, silently, and
 *   the customer just thinks the app is slow.
 *
 * What is used instead is a short ordered probe of {@link HubCandidate}s over
 * plain HTTP `/health`, which is a single round trip on a LAN and works
 * through every router setting above. The candidate list comes from three
 * places, in this order:
 *
 *   1. the address that worked last time, which is the overwhelmingly common
 *      case and costs one request;
 *   2. the hostname the hub advertises over DHCP (`veyviz.local`, and the bare
 *      `veyviz`, which is what a router's own DNS usually serves);
 *   3. anything the installer pinned during provisioning.
 *
 * When mDNS is added later it becomes a fourth source of candidates feeding the
 * same probe, and nothing else in this file changes.
 */

import type { Clock } from './clock';
import { requestJson } from './http';
import { API_ROOT } from './protocol';
import type { Endpoint, FetchLike } from './types';

/** Hub port. ESPHome's dashboard is 6052; Home Assistant is 8123; this is ours. */
export const DEFAULT_HUB_PORT = 8123;

/**
 * How long a single LAN probe may take.
 *
 * On a working LAN `/health` answers in single-digit milliseconds. This is not
 * a latency budget, it is the point at which we stop hoping: a candidate that
 * has not answered in six hundred milliseconds is not the hub, and continuing
 * to wait for it delays the cloud fallback the customer is actually going to
 * need.
 */
export const DEFAULT_PROBE_TIMEOUT_MS = 600;

/** What the hub said about itself. Mirrors `GET /api/v1/health`. */
export interface HealthReport {
  readonly site: string;
  readonly status: 'ok' | 'degraded' | string;
  readonly devicesTotal: number;
  readonly devicesConnected: number;
  readonly provisioned: boolean;
}

export interface ProbeResult {
  readonly authority: string;
  readonly health: HealthReport;
  readonly roundTripMs: number;
}

export interface HubCandidate {
  /** `host` or `host:port`. */
  readonly authority: string;
  /** Where the candidate came from. Diagnostics only. */
  readonly source: 'last-known' | 'hostname' | 'configured';
}

export interface DiscoveryOptions {
  readonly candidates: readonly HubCandidate[];
  readonly clock: Clock;
  readonly fetchImpl: FetchLike;
  readonly token?: string | null;
  readonly timeoutMs?: number;
  /**
   * Refuse a hub whose `site` is not this.
   *
   * A phone that has been on this WiFi before holds a last-known IP. DHCP
   * hands that IP to a television six weeks later; or the customer is at a
   * friend's house who also has Veyviz. Both end with the app talking
   * confidently to the wrong house, and the second one ends with them
   * switching somebody else's lights. Checking the site name costs nothing and
   * closes both.
   */
  readonly expectSite?: string | null;
}

/**
 * Build the candidate list, in the order it should be probed.
 *
 * Deduplicated, preserving first appearance -- so a configured address that
 * happens to be the last-known one is probed once, in the fast position.
 */
export function hubCandidates(input: {
  lastKnown?: string | null;
  configured?: readonly string[];
  hostnames?: readonly string[];
  port?: number;
}): HubCandidate[] {
  const port = input.port ?? DEFAULT_HUB_PORT;
  const withPort = (host: string): string =>
    host.includes(':') || host.endsWith(']') ? host : `${host}:${port}`;

  const out: HubCandidate[] = [];
  const seen = new Set<string>();
  const push = (host: string | null | undefined, source: HubCandidate['source']): void => {
    const trimmed = (host ?? '').trim();
    if (trimmed.length === 0) {
      return;
    }
    const authority = withPort(trimmed);
    if (seen.has(authority)) {
      return;
    }
    seen.add(authority);
    out.push({ authority, source });
  };

  push(input.lastKnown, 'last-known');
  for (const host of input.hostnames ?? ['veyviz.local', 'veyviz']) {
    push(host, 'hostname');
  }
  for (const host of input.configured ?? []) {
    push(host, 'configured');
  }
  return out;
}

/** REST base for an authority on the LAN. Always plain HTTP; see below. */
export function localHttpUrl(authority: string): string {
  // No TLS on the LAN, deliberately. A hub on an SD card cannot hold a
  // certificate any phone will trust without either a public name (which means
  // the house is in DNS) or a private CA the customer has to install. What
  // protects this path is that it is not routable: `require_local_bind` in
  // `hub/veyviz_agent/api.py` refuses to listen anywhere the internet can reach,
  // and the site token authorises every request. Away from the house the tunnel
  // is `wss://` and TLS applies there, which is the leg that needs it.
  return `http://${authority}${API_ROOT}`;
}

export function localWsUrl(authority: string): string {
  return `ws://${authority}${API_ROOT}`;
}

/** An {@link Endpoint} for a probed local hub. */
export function localEndpoint(result: ProbeResult): Endpoint {
  return {
    path: 'local',
    authority: result.authority,
    httpUrl: localHttpUrl(result.authority),
    wsUrl: localWsUrl(result.authority),
    site: result.health.site,
  };
}

function readHealth(body: Record<string, unknown>): HealthReport | null {
  if (body['ok'] !== true) {
    return null;
  }
  const site = typeof body['site'] === 'string' ? (body['site'] as string) : '';
  const status = typeof body['status'] === 'string' ? (body['status'] as string) : 'ok';
  return {
    site,
    status,
    devicesTotal: typeof body['devices_total'] === 'number' ? (body['devices_total'] as number) : 0,
    devicesConnected:
      typeof body['devices_connected'] === 'number' ? (body['devices_connected'] as number) : 0,
    provisioned: body['provisioned'] === true,
  };
}

/** Probe one candidate. Resolves to `null` for anything that is not our hub. */
export async function probeHub(
  authority: string,
  options: Omit<DiscoveryOptions, 'candidates'>,
): Promise<ProbeResult | null> {
  const timeoutMs = options.timeoutMs ?? DEFAULT_PROBE_TIMEOUT_MS;
  try {
    const result = await requestJson({
      url: `${localHttpUrl(authority)}/health`,
      token: options.token ?? null,
      timeoutMs,
      clock: options.clock,
      fetchImpl: options.fetchImpl,
    });
    if (!result.ok) {
      return null;
    }
    const health = readHealth(result.body);
    if (health === null) {
      return null;
    }
    const expected = options.expectSite;
    if (expected !== undefined && expected !== null && expected !== '' && health.site !== expected) {
      // Reachable, healthy, and not this customer's house.
      return null;
    }
    return { authority, health, roundTripMs: result.roundTripMs };
  } catch {
    // A timeout, a refused connection, a printer answering HTML. All the same
    // answer: not the hub.
    return null;
  }
}

/**
 * Find the hub, or return `null`.
 *
 * Two waves. The first candidate -- the address that worked last time -- is
 * probed alone, because it is right almost every time and answering in one
 * round trip is the difference between the app feeling instant and the app
 * feeling like it is thinking. Everything else is probed in parallel, and the
 * first to answer wins.
 *
 * `null` is not an error. It is the normal answer when the customer is at work,
 * and it is what sends the manager to the tunnel.
 */
export async function discoverLocalHub(
  options: DiscoveryOptions,
): Promise<ProbeResult | null> {
  const candidates = options.candidates;
  if (candidates.length === 0) {
    return null;
  }

  const first = candidates[0];
  if (first !== undefined && first.source === 'last-known') {
    const hit = await probeHub(first.authority, options);
    if (hit !== null) {
      return hit;
    }
    return raceProbes(candidates.slice(1), options);
  }
  return raceProbes(candidates, options);
}

/**
 * Probe every candidate at once and take the first that answers.
 *
 * Resolving on the first success rather than awaiting them all is what keeps a
 * long candidate list cheap: five parallel probes on a LAN cost one round trip,
 * not five.
 */
async function raceProbes(
  candidates: readonly HubCandidate[],
  options: Omit<DiscoveryOptions, 'candidates'>,
): Promise<ProbeResult | null> {
  if (candidates.length === 0) {
    return null;
  }
  return new Promise<ProbeResult | null>((resolve) => {
    let outstanding = candidates.length;
    let settled = false;
    for (const candidate of candidates) {
      void probeHub(candidate.authority, options).then((result) => {
        outstanding -= 1;
        if (settled) {
          return;
        }
        if (result !== null) {
          settled = true;
          resolve(result);
          return;
        }
        if (outstanding === 0) {
          settled = true;
          resolve(null);
        }
      });
    }
  });
}
