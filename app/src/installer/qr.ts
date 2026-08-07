/**
 * The QR code on the side of every Veyviz node, and how a phone reads it.
 *
 * WHY THE STICKER CARRIES THE KEY
 * -------------------------------
 * A node arrives at a house with an ESPHome native-API encryption key already
 * flashed. The hub needs that key to talk to it. The alternatives to putting it
 * on the sticker are: type a 44-character base64 string off a label while
 * standing on a ladder, or fetch it from the cloud — and the cloud is exactly
 * what is not there. Provisioning happens *before* the house has working WiFi;
 * that is the entire point of doing it from a phone.
 *
 * So the payload is self-contained and the parser is strict:
 *
 * ```
 * VEYVIZ:1|N=sw_bed1|T=switch4|M=A0B1C2D3E4F5|K=<44-char base64>|C=<4 hex>
 * ```
 *
 * `C` is a CRC-16/CCITT-FALSE over everything before `|C=`. It is not security
 * — anyone holding the sticker has the key anyway — it is a defence against a
 * misread. A camera that turns `8` into `B` in a base64 key produces a node the
 * hub cannot decrypt, and the installer discovers that after the plate is back
 * on the wall. Failing the scan is enormously cheaper.
 *
 * The parser accepts the same payload wrapped in a `https://veyviz.in/d/...`
 * URL, because a sticker that a member of the public scans should land on a
 * page rather than on a string of nonsense. Nothing about the parse changes.
 */

export const QR_PREFIX = 'VEYVIZ:';
export const QR_VERSION = 1;
export const URL_PREFIX = 'https://veyviz.in/d/';

/** Node types this app knows how to provision. Anything else is refused. */
export const DEVICE_TYPES: readonly string[] = [
  'switch4',
  'db_module',
  'presence',
  'utility',
  'gate',
  'hub',
];

export interface ScannedDevice {
  readonly name: string;
  readonly deviceType: string;
  /** Twelve uppercase hex digits, no separators. */
  readonly mac: string;
  /** ESPHome native-API key, base64. Held in memory, never logged. */
  readonly encryptionKey: string;
  /** mDNS name the node will answer on before it has a static lease. */
  readonly defaultHost: string;
}

export class QrRejected extends Error {
  readonly reason: QrRejectReason;

  constructor(reason: QrRejectReason, message: string) {
    super(message);
    this.name = 'QrRejected';
    this.reason = reason;
  }
}

export type QrRejectReason =
  | 'not-a-veyviz-code'
  | 'unsupported-version'
  | 'checksum'
  | 'missing-field'
  | 'bad-field'
  | 'unknown-device-type';

/**
 * Parse a scanned string.
 *
 * Throws {@link QrRejected} with a reason the scan screen can turn into one
 * sentence of advice. It never returns a partially populated device: half a
 * provisioning record is worse than none, because it looks like progress.
 */
export function parseDeviceQr(raw: string): ScannedDevice {
  const text = normalise(raw);
  if (!text.startsWith(QR_PREFIX)) {
    throw new QrRejected(
      'not-a-veyviz-code',
      'That is not a Veyviz device code. The sticker is on the side of the module, ' +
        'next to the terminal numbers.',
    );
  }
  const body = text.slice(QR_PREFIX.length);
  const parts = body.split('|');
  const versionText = parts[0] ?? '';
  const version = Number.parseInt(versionText, 10);
  if (!Number.isInteger(version)) {
    throw new QrRejected('unsupported-version', 'The code has no version number.');
  }
  if (version !== QR_VERSION) {
    throw new QrRejected(
      'unsupported-version',
      `This code is version ${version} and this app understands version ${QR_VERSION}. ` +
        'Update the app before provisioning this batch.',
    );
  }

  const fields = new Map<string, string>();
  for (const part of parts.slice(1)) {
    const equals = part.indexOf('=');
    if (equals <= 0) {
      continue;
    }
    fields.set(part.slice(0, equals).toUpperCase(), part.slice(equals + 1));
  }

  const checksum = fields.get('C');
  if (checksum === undefined) {
    throw new QrRejected('missing-field', 'The code has no checksum.');
  }
  const checksumIndex = text.lastIndexOf('|C=');
  const covered = text.slice(0, checksumIndex);
  const expected = crc16(covered);
  if (checksum.toUpperCase() !== expected) {
    throw new QrRejected(
      'checksum',
      'The code did not read cleanly — the checksum does not match. Clean the sticker, ' +
        'get more light on it and scan again. Do not type it in by hand.',
    );
  }

  const name = fields.get('N') ?? '';
  const deviceType = fields.get('T') ?? '';
  const mac = (fields.get('M') ?? '').toUpperCase();
  const encryptionKey = fields.get('K') ?? '';

  if (name.length === 0 || deviceType.length === 0 || mac.length === 0) {
    throw new QrRejected(
      'missing-field',
      'The code is missing the node name, its type or its MAC address.',
    );
  }
  if (!/^[a-z][a-z0-9_]{1,30}$/.test(name)) {
    throw new QrRejected(
      'bad-field',
      `"${name}" is not a valid node name. Names are lower case, start with a letter ` +
        'and contain only letters, digits and underscores — they become hostnames.',
    );
  }
  if (!/^[0-9A-F]{12}$/.test(mac)) {
    throw new QrRejected('bad-field', `"${mac}" is not a 12-digit MAC address.`);
  }
  if (!DEVICE_TYPES.includes(deviceType)) {
    throw new QrRejected(
      'unknown-device-type',
      `This app does not know the device type "${deviceType}". It knows: ` +
        `${DEVICE_TYPES.join(', ')}.`,
    );
  }
  if (encryptionKey.length > 0 && !/^[A-Za-z0-9+/]{43}=$/.test(encryptionKey)) {
    throw new QrRejected(
      'bad-field',
      'The encryption key on the sticker is not a 32-byte base64 value. The scan is ' +
        'probably a misread; try again in better light.',
    );
  }

  return {
    name,
    deviceType,
    mac,
    encryptionKey,
    defaultHost: `${name}.local`,
  };
}

/** Build a payload. Used by the label printer, and by every test in here. */
export function encodeDeviceQr(device: {
  readonly name: string;
  readonly deviceType: string;
  readonly mac: string;
  readonly encryptionKey?: string;
}): string {
  const mac = device.mac.toUpperCase().replace(/[^0-9A-F]/g, '');
  const withoutChecksum =
    `${QR_PREFIX}${QR_VERSION}` +
    `|N=${device.name}` +
    `|T=${device.deviceType}` +
    `|M=${mac}` +
    (device.encryptionKey !== undefined && device.encryptionKey.length > 0
      ? `|K=${device.encryptionKey}`
      : '');
  return `${withoutChecksum}|C=${crc16(withoutChecksum)}`;
}

/** Strip a URL wrapper and the whitespace a camera picks up. */
export function normalise(raw: string): string {
  let text = raw.trim();
  if (text.toLowerCase().startsWith(URL_PREFIX.toLowerCase())) {
    text = decodeURIComponent(text.slice(URL_PREFIX.length));
  }
  // Some scanners hand back the payload with a trailing newline, and some
  // sticker printers wrap long payloads. Neither is a different code.
  return text.replace(/[\r\n]+/g, '').trim();
}

/**
 * CRC-16/CCITT-FALSE, four uppercase hex digits.
 *
 * Chosen because it is four characters on a sticker that is already crowded and
 * because it catches every single-character misread, which is the failure mode
 * that matters here.
 */
export function crc16(input: string): string {
  let crc = 0xffff;
  for (let index = 0; index < input.length; index += 1) {
    crc ^= (input.charCodeAt(index) & 0xff) << 8;
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc & 0x8000) !== 0 ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff;
    }
  }
  return crc.toString(16).toUpperCase().padStart(4, '0');
}

/** One sentence of advice per rejection reason, for the scan screen. */
export function adviceFor(reason: QrRejectReason): string {
  switch (reason) {
    case 'not-a-veyviz-code':
      return 'Scan the sticker on the side of the module, not the carton barcode.';
    case 'unsupported-version':
      return 'Update the app. This batch of stickers is newer than this build.';
    case 'checksum':
      return 'The scan was misread. More light, steadier hands, and do not type it in.';
    case 'missing-field':
    case 'bad-field':
      return 'The sticker is damaged. Use the spare sticker in the box or call the office.';
    case 'unknown-device-type':
    default:
      return 'This app cannot provision that device type yet.';
  }
}
