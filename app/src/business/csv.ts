/**
 * CSV, written to be opened in Excel by an accountant, not by a parser.
 *
 * Three things this does that a `rows.map(r => r.join(',')).join('\n')` does
 * not, and all three have bitten somebody:
 *
 * 1. **RFC 4180 quoting, with CRLF line endings.** A shop called `Kumar & Sons,
 *    Kaloor` has a comma in it, and a review note has newlines in it. Both are
 *    normal, and both silently shift every column to the right in the file the
 *    customer opens.
 * 2. **Formula injection is neutralised.** A cell beginning `=`, `+`, `-`, `@`,
 *    a tab or a carriage return is executed by Excel and by LibreOffice when
 *    the file is opened. Review notes are free text typed by staff, and this
 *    file is emailed to a head office. The guard prefixes such a cell with an
 *    apostrophe, which Excel strips on display, so the accountant sees what was
 *    typed and the spreadsheet does not fetch a URL.
 * 3. **`null` is written as an empty cell, never as `0` or as the string
 *    "null".** An unpriced incident must not sum into a total, and a
 *    spreadsheet's SUM() over an empty cell is the only behaviour that gets
 *    that right.
 *
 * A UTF-8 BOM is emitted by default, because Excel on Windows reads a
 * BOM-less UTF-8 file as the system codepage and renders every Malayalam name
 * as mojibake.
 */

export type CsvCell = string | number | boolean | null | undefined;

export interface CsvOptions {
  /** Emit a UTF-8 byte-order mark. Default true. */
  readonly bom?: boolean;
  /** Line ending. Default CRLF, which is what RFC 4180 says and Excel wants. */
  readonly eol?: '\r\n' | '\n';
  readonly delimiter?: ',' | ';' | '\t';
}

export const UTF8_BOM = '﻿';

/** Characters that make a spreadsheet treat a cell as a formula. */
const DANGEROUS_PREFIX = /^[=+\-@\t\r]/;

export function csvCell(value: CsvCell, delimiter = ','): string {
  if (value === null || value === undefined) {
    return '';
  }
  const wasString = typeof value === 'string';
  let text = wasString ? (value as string) : String(value);
  // Only text is guarded. A negative *number* is a number, and prefixing it
  // would break every SUM() in the file the accountant opens.
  if (wasString && DANGEROUS_PREFIX.test(text)) {
    // A leading apostrophe is the documented Excel escape and is stripped on
    // display. A negative *number* is safe and never reaches here as a string,
    // so this does not mangle "-500" written as a number.
    text = `'${text}`;
  }
  const mustQuote =
    text.includes(delimiter) ||
    text.includes('"') ||
    text.includes('\n') ||
    text.includes('\r') ||
    text !== text.trim();
  if (!mustQuote) {
    return text;
  }
  return `"${text.replace(/"/g, '""')}"`;
}

export function csvRow(cells: readonly CsvCell[], options: CsvOptions = {}): string {
  const delimiter = options.delimiter ?? ',';
  return cells.map((cell) => csvCell(cell, delimiter)).join(delimiter);
}

export interface CsvTable {
  readonly headers: readonly string[];
  readonly rows: readonly (readonly CsvCell[])[];
}

export function toCsv(table: CsvTable, options: CsvOptions = {}): string {
  const eol = options.eol ?? '\r\n';
  const lines = [csvRow(table.headers, options)];
  for (const row of table.rows) {
    if (row.length !== table.headers.length) {
      throw new Error(
        `CSV row has ${row.length} cells but the header has ${table.headers.length}. ` +
          'A ragged CSV is a file whose columns silently mean something different ' +
          'halfway down.',
      );
    }
    lines.push(csvRow(row, options));
  }
  const body = lines.join(eol) + eol;
  return (options.bom ?? true) ? UTF8_BOM + body : body;
}

/** Parse a CSV back. Used by the tests, and by the import of a POS export. */
export function parseCsv(text: string, delimiter = ','): string[][] {
  const input = text.startsWith(UTF8_BOM) ? text.slice(1) : text;
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = '';
  let quoted = false;
  let index = 0;
  while (index < input.length) {
    const character = input[index]!;
    if (quoted) {
      if (character === '"') {
        if (input[index + 1] === '"') {
          cell += '"';
          index += 2;
          continue;
        }
        quoted = false;
        index += 1;
        continue;
      }
      cell += character;
      index += 1;
      continue;
    }
    if (character === '"') {
      quoted = true;
      index += 1;
      continue;
    }
    if (character === delimiter) {
      row.push(cell);
      cell = '';
      index += 1;
      continue;
    }
    if (character === '\r' || character === '\n') {
      row.push(cell);
      rows.push(row);
      row = [];
      cell = '';
      index += input[index] === '\r' && input[index + 1] === '\n' ? 2 : 1;
      continue;
    }
    cell += character;
    index += 1;
  }
  if (cell.length > 0 || row.length > 0) {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}
