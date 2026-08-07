/**
 * The only two places this layer touches the outside world.
 *
 * React Native provides a global `WebSocket` and a global `fetch`, and both are
 * read here and nowhere else. That is what keeps the rest of `src/connection`
 * free of any `react-native` import and therefore runnable under `npx jest` on
 * a machine with no device attached -- and it is also what lets an integration
 * test point the whole app at a hub running on `localhost` by passing different
 * factories, without a single line of production code knowing about it.
 */

import type { FetchLike, WebSocketFactory, WebSocketLike } from './types';

interface GlobalWithTransports {
  WebSocket?: new (url: string) => WebSocketLike;
  fetch?: FetchLike;
}

/** The platform `WebSocket`, or a factory that explains its own absence. */
export function platformWebSocketFactory(): WebSocketFactory {
  const Ctor = (globalThis as GlobalWithTransports).WebSocket;
  if (typeof Ctor !== 'function') {
    return () => {
      throw new Error(
        'no global WebSocket. Pass an explicit webSocketFactory: this build is ' +
          'running somewhere React Native has not installed one.',
      );
    };
  }
  return (url: string) => new Ctor(url);
}

/** The platform `fetch`, or a function that explains its own absence. */
export function platformFetch(): FetchLike {
  const impl = (globalThis as GlobalWithTransports).fetch;
  if (typeof impl !== 'function') {
    return () =>
      Promise.reject(
        new Error(
          'no global fetch. Pass an explicit fetchImpl: this build is running ' +
            'somewhere React Native has not installed one.',
        ),
      );
  }
  return (url, init) => impl(url, init);
}
