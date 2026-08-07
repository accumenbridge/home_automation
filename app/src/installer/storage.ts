/**
 * Local storage, as a port.
 *
 * The installer app's defining constraint is that it works in a house with no
 * internet, on a phone that may be closed, killed by Android's battery saver,
 * or dropped. Everything the surveyor types must survive all three, so every
 * mutation is written to a key/value store immediately.
 *
 * The store is an interface rather than an import of `AsyncStorage` for the
 * usual reason in this repository: the logic is then testable with `npx jest`
 * on a box with no device. {@link MemoryStore} is the test double;
 * {@link asyncStorageAdapter} wraps the real thing at the app's entry point.
 */

export interface KeyValueStore {
  get(key: string): Promise<string | null>;
  set(key: string, value: string): Promise<void>;
  remove(key: string): Promise<void>;
  keys(): Promise<string[]>;
}

export class MemoryStore implements KeyValueStore {
  private readonly map = new Map<string, string>();
  /** Set to make the next write fail. Models a full disk. */
  failNextWrite: string | null = null;

  async get(key: string): Promise<string | null> {
    return this.map.get(key) ?? null;
  }

  async set(key: string, value: string): Promise<void> {
    if (this.failNextWrite !== null) {
      const message = this.failNextWrite;
      this.failNextWrite = null;
      throw new Error(message);
    }
    this.map.set(key, value);
  }

  async remove(key: string): Promise<void> {
    this.map.delete(key);
  }

  async keys(): Promise<string[]> {
    return [...this.map.keys()].sort();
  }

  /** Test helper: the raw contents. */
  dump(): Record<string, string> {
    return Object.fromEntries(this.map);
  }
}

/** The shape of React Native's `AsyncStorage`, without importing it. */
export interface AsyncStorageLike {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  removeItem(key: string): Promise<void>;
  getAllKeys(): Promise<readonly string[]>;
}

export function asyncStorageAdapter(storage: AsyncStorageLike): KeyValueStore {
  return {
    get: (key) => storage.getItem(key),
    set: (key, value) => storage.setItem(key, value),
    remove: (key) => storage.removeItem(key),
    keys: async () => [...(await storage.getAllKeys())],
  };
}

/** Prefix every key. Keeps one job's data separable from another's. */
export function namespaced(store: KeyValueStore, prefix: string): KeyValueStore {
  const full = (key: string): string => `${prefix}:${key}`;
  return {
    get: (key) => store.get(full(key)),
    set: (key, value) => store.set(full(key), value),
    remove: (key) => store.remove(full(key)),
    keys: async () =>
      (await store.keys())
        .filter((key) => key.startsWith(`${prefix}:`))
        .map((key) => key.slice(prefix.length + 1)),
  };
}

/**
 * A typed JSON document in the store.
 *
 * `read` returns `null` rather than throwing on corrupt JSON, and reports the
 * corruption through `onCorrupt`. A survey that cannot be parsed must not stop
 * the app from opening: the surveyor is standing in the customer's kitchen and
 * a crash loop there is the worst possible outcome. The corrupt value is kept
 * under `<key>.corrupt` so the office can recover what was typed.
 */
export class JsonDocument<T> {
  private readonly store: KeyValueStore;
  private readonly key: string;
  private readonly onCorrupt: ((raw: string, error: unknown) => void) | null;

  constructor(
    store: KeyValueStore,
    key: string,
    onCorrupt: ((raw: string, error: unknown) => void) | null = null,
  ) {
    this.store = store;
    this.key = key;
    this.onCorrupt = onCorrupt;
  }

  async read(): Promise<T | null> {
    const raw = await this.store.get(this.key);
    if (raw === null) {
      return null;
    }
    try {
      return JSON.parse(raw) as T;
    } catch (error) {
      await this.store.set(`${this.key}.corrupt`, raw);
      this.onCorrupt?.(raw, error);
      return null;
    }
  }

  async write(value: T): Promise<void> {
    await this.store.set(this.key, JSON.stringify(value));
  }

  async clear(): Promise<void> {
    await this.store.remove(this.key);
  }
}
