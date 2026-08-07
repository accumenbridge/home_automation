/**
 * What a screen component is given.
 *
 * The document, the connection status and a client. Nothing else, and in
 * particular no navigation object: a screen that could navigate could also
 * decide when to, and these five are windows onto a house, not a state machine.
 * The tab bar owns which one is showing.
 *
 * `client` may be `null` -- before the first connection, and in the Malayalam
 * preview. Controls are built from `status`, so a null client cannot make a
 * disabled button enabled; it only means a press has nowhere to go, which
 * `useCommandRunner` handles by doing nothing rather than by throwing.
 */

import type { VeyvizClient } from '../../api/client';
import type { ScreenInput } from './present';

export interface ScreenProps extends ScreenInput {
  readonly client: VeyvizClient | null;
  /** Pull to refresh. The screen never polls on its own. */
  readonly onRefresh?: () => void;
  readonly refreshing?: boolean;
}
