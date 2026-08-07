/**
 * A PDF writer, in about four hundred lines and with no dependencies.
 *
 * WHY THIS IS HAND-WRITTEN
 * ------------------------
 * The Business shell has to hand a shop owner a document they can forward to an
 * accountant, an insurer or a lawyer. That means a real file, not a screenshot
 * and not an HTML page that renders differently on the recipient's phone. The
 * usual answer is a React Native PDF library, which means a native module,
 * which means the app can no longer be built or tested without a toolchain —
 * and this repository's whole app test story (`app/jest.config.js`) is that the
 * logic runs on a CI box with no emulator. A few hundred lines of PDF 1.4 keeps
 * that.
 *
 * WHAT IT PRODUCES
 * ----------------
 * PDF 1.4, uncompressed content streams, the three Helvetica core fonts (which
 * every reader has and which therefore need no embedding), a correct
 * cross-reference table, and page numbering that knows the total. Text is
 * measured against the real Helvetica advance widths, so columns line up and
 * long cells are truncated with an ellipsis instead of running into the next
 * column.
 *
 * WHAT IT DELIBERATELY DOES NOT DO
 * --------------------------------
 * No Malayalam. The core fonts are WinAnsi and cannot represent it, and
 * embedding a Malayalam OpenType face with its shaping tables is a different
 * project. {@link toWinAnsi} replaces anything outside the encoding and
 * {@link PdfDocument.droppedCharacters} counts it, so a report generated from
 * Malayalam site names is *reported* as lossy rather than silently arriving as
 * a page of question marks. The screen offers CSV, which is UTF-8, for that
 * case.
 */

// --------------------------------------------------------------- text metrics

/** Helvetica advance widths, 1/1000 em, for code points 32..126. */
const HELVETICA: readonly number[] = [
  278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556,
  556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722,
  722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722,
  667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556,
  556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500,
  500, 334, 260, 334, 584,
];

/** Helvetica-Bold advance widths, same range. */
const HELVETICA_BOLD: readonly number[] = [
  278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556,
  556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722,
  722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611, 722,
  667, 944, 667, 667, 611, 333, 278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611,
  611, 278, 278, 556, 278, 889, 611, 611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556,
  500, 389, 280, 389, 584,
];

export type PdfFont = 'regular' | 'bold' | 'italic';

const FONT_RESOURCE: Readonly<Record<PdfFont, string>> = {
  regular: 'F1',
  bold: 'F2',
  italic: 'F3',
};

/** Width of `text` at `size` points. Exported: column fitting is testable. */
export function textWidth(text: string, size: number, font: PdfFont = 'regular'): number {
  const table = font === 'bold' ? HELVETICA_BOLD : HELVETICA;
  let units = 0;
  for (const character of toWinAnsi(text)) {
    const code = character.charCodeAt(0);
    // Anything outside the measured range gets the width of a lower-case 'n',
    // which is close enough for the accented Latin the table does not carry and
    // is never reached for ASCII.
    units += code >= 32 && code <= 126 ? (table[code - 32] ?? 556) : 556;
  }
  return (units * size) / 1000;
}

/** Cut a string to fit a width, with an ellipsis when it had to be cut. */
export function fitText(
  text: string,
  maxWidth: number,
  size: number,
  font: PdfFont = 'regular',
): string {
  if (textWidth(text, size, font) <= maxWidth) {
    return text;
  }
  const ellipsis = '...';
  const budget = maxWidth - textWidth(ellipsis, size, font);
  if (budget <= 0) {
    return '';
  }
  let out = '';
  for (const character of text) {
    if (textWidth(out + character, size, font) > budget) {
      break;
    }
    out += character;
  }
  return out.trimEnd() + ellipsis;
}

/** Greedy word wrap to a width. Long unbreakable words are hard-split. */
export function wrapText(
  text: string,
  maxWidth: number,
  size: number,
  font: PdfFont = 'regular',
): string[] {
  const lines: string[] = [];
  for (const paragraph of text.split('\n')) {
    let line = '';
    for (const word of paragraph.split(/\s+/).filter((part) => part.length > 0)) {
      const candidate = line.length === 0 ? word : `${line} ${word}`;
      if (textWidth(candidate, size, font) <= maxWidth) {
        line = candidate;
        continue;
      }
      if (line.length > 0) {
        lines.push(line);
        line = '';
      }
      if (textWidth(word, size, font) <= maxWidth) {
        line = word;
        continue;
      }
      let chunk = '';
      for (const character of word) {
        if (textWidth(chunk + character, size, font) > maxWidth) {
          lines.push(chunk);
          chunk = '';
        }
        chunk += character;
      }
      line = chunk;
    }
    lines.push(line);
  }
  return lines;
}

// ------------------------------------------------------------------ encoding

/** Characters the core fonts cannot draw, mapped to something they can. */
const SUBSTITUTIONS: Readonly<Record<string, string>> = {
  '₹': 'Rs.', // ₹ — not in WinAnsi. Spelling it out beats a black box.
  '‘': "'",
  '’': "'",
  '“': '"',
  '”': '"',
  '–': '-',
  '—': '-',
  '…': '...',
  ' ': ' ',
  '→': '->',
  '✓': 'Y',
  '✗': 'N',
  '☐': '[ ]',
  '☑': '[x]',
  '°': '°',
};

/**
 * Fold a string into WinAnsi.
 *
 * Returns the text and how many characters could not be represented, so the
 * caller can *say so* on the page rather than pretending the export was clean.
 */
export function toWinAnsiCounted(text: string): { text: string; dropped: number } {
  let out = '';
  let dropped = 0;
  for (const character of text) {
    const substitute = SUBSTITUTIONS[character];
    if (substitute !== undefined) {
      out += substitute;
      continue;
    }
    const code = character.codePointAt(0) ?? 0;
    if (code >= 32 && code <= 126) {
      out += character;
    } else if (code >= 160 && code <= 255) {
      out += character;
    } else if (character === '\n' || character === '\t') {
      out += character === '\t' ? '    ' : character;
    } else {
      out += '?';
      dropped += 1;
    }
  }
  return { text: out, dropped };
}

export function toWinAnsi(text: string): string {
  return toWinAnsiCounted(text).text;
}

/** Escape for a PDF literal string. */
function pdfString(text: string): string {
  return `(${text.replace(/[\\()]/g, (character) => `\\${character}`).replace(/\r/g, '')})`;
}

// -------------------------------------------------------------------- layout

export interface PdfOptions {
  readonly title: string;
  readonly subtitle?: string;
  /** Page width and height in points. Default A4. */
  readonly pageWidth?: number;
  readonly pageHeight?: number;
  readonly margin?: number;
  /** Printed at the foot of every page, left of the page number. */
  readonly footer?: string;
}

export const A4_WIDTH = 595.28;
export const A4_HEIGHT = 841.89;

export interface TableColumn {
  readonly header: string;
  /** Relative weight; columns share the content width in proportion. */
  readonly weight: number;
  readonly align?: 'left' | 'right';
}

interface Op {
  readonly text: string;
}

export class PdfDocument {
  private readonly options: Required<Omit<PdfOptions, 'subtitle' | 'footer'>> &
    Pick<PdfOptions, 'subtitle' | 'footer'>;
  private pages: Op[][] = [];
  private current: Op[] = [];
  private cursorY: number;
  private dropped = 0;

  constructor(options: PdfOptions) {
    this.options = {
      title: options.title,
      subtitle: options.subtitle,
      footer: options.footer,
      pageWidth: options.pageWidth ?? A4_WIDTH,
      pageHeight: options.pageHeight ?? A4_HEIGHT,
      margin: options.margin ?? 48,
    };
    this.cursorY = this.options.pageHeight - this.options.margin;
    this.pages.push(this.current);
    this.titleBlock();
  }

  /** How many characters the core fonts could not draw. Reported on page 1. */
  get droppedCharacters(): number {
    return this.dropped;
  }

  get pageCount(): number {
    return this.pages.length;
  }

  private get contentWidth(): number {
    return this.options.pageWidth - this.options.margin * 2;
  }

  private titleBlock(): void {
    this.text(this.options.title, { size: 18, font: 'bold' });
    if (this.options.subtitle !== undefined) {
      this.text(this.options.subtitle, { size: 10, font: 'italic', gap: 4 });
    }
    this.rule();
  }

  /** Force a new page. The table renderer uses it; callers rarely need it. */
  newPage(): void {
    this.current = [];
    this.pages.push(this.current);
    this.cursorY = this.options.pageHeight - this.options.margin;
  }

  private ensure(height: number): void {
    if (this.cursorY - height < this.options.margin + 28) {
      this.newPage();
    }
  }

  private draw(x: number, y: number, text: string, size: number, font: PdfFont): void {
    const encoded = toWinAnsiCounted(text);
    this.dropped += encoded.dropped;
    this.current.push({
      text: `BT /${FONT_RESOURCE[font]} ${size} Tf 1 0 0 1 ${round(x)} ${round(y)} Tm ${pdfString(
        encoded.text,
      )} Tj ET`,
    });
  }

  text(
    body: string,
    options: { size?: number; font?: PdfFont; gap?: number; indent?: number } = {},
  ): this {
    const size = options.size ?? 10;
    const font = options.font ?? 'regular';
    const indent = options.indent ?? 0;
    const leading = size * 1.35;
    for (const line of wrapText(body, this.contentWidth - indent, size, font)) {
      this.ensure(leading);
      this.cursorY -= leading;
      this.draw(this.options.margin + indent, this.cursorY, line, size, font);
    }
    this.cursorY -= options.gap ?? 6;
    return this;
  }

  heading(body: string): this {
    this.ensure(30);
    this.cursorY -= 8;
    return this.text(body, { size: 13, font: 'bold', gap: 4 });
  }

  /** A horizontal rule the width of the content area. */
  rule(): this {
    this.ensure(10);
    this.cursorY -= 6;
    this.current.push({
      text: `0.6 w 0.6 0.6 0.6 RG ${round(this.options.margin)} ${round(
        this.cursorY,
      )} m ${round(this.options.pageWidth - this.options.margin)} ${round(this.cursorY)} l S`,
    });
    this.cursorY -= 8;
    return this;
  }

  /** Label/value pairs, the shape most of a report's front matter takes. */
  keyValues(rows: readonly (readonly [string, string])[]): this {
    const labelWidth = Math.min(
      170,
      rows.reduce((widest, [label]) => Math.max(widest, textWidth(label, 10, 'bold') + 12), 0),
    );
    for (const [label, value] of rows) {
      const lines = wrapText(value, this.contentWidth - labelWidth, 10);
      this.ensure(lines.length * 14);
      this.cursorY -= 14;
      this.draw(this.options.margin, this.cursorY, label, 10, 'bold');
      lines.forEach((line, index) => {
        if (index > 0) {
          this.cursorY -= 14;
        }
        this.draw(this.options.margin + labelWidth, this.cursorY, line, 10, 'regular');
      });
    }
    this.cursorY -= 6;
    return this;
  }

  /**
   * A table, with its header repeated on every page it spans.
   *
   * Repeating the header is not decoration. A five-page incident report whose
   * columns are only labelled on page one is a report whose page four gets
   * misread, and the column being misread is the rupee one.
   */
  table(columns: readonly TableColumn[], rows: readonly (readonly string[])[]): this {
    const totalWeight = columns.reduce((total, column) => total + column.weight, 0) || 1;
    const widths = columns.map((column) => (column.weight / totalWeight) * this.contentWidth);
    const rowHeight = 15;

    const header = (): void => {
      this.ensure(rowHeight * 2);
      this.cursorY -= rowHeight;
      let x = this.options.margin;
      columns.forEach((column, index) => {
        const width = widths[index] ?? 0;
        const label = fitText(column.header, width - 6, 9, 'bold');
        const offset =
          column.align === 'right' ? width - 4 - textWidth(label, 9, 'bold') : 0;
        this.draw(x + offset, this.cursorY, label, 9, 'bold');
        x += width;
      });
      this.cursorY -= 4;
      this.current.push({
        text: `0.4 w 0.75 0.75 0.75 RG ${round(this.options.margin)} ${round(
          this.cursorY,
        )} m ${round(this.options.pageWidth - this.options.margin)} ${round(this.cursorY)} l S`,
      });
    };

    header();
    for (const row of rows) {
      if (this.cursorY - rowHeight < this.options.margin + 28) {
        this.newPage();
        header();
      }
      this.cursorY -= rowHeight;
      let x = this.options.margin;
      columns.forEach((column, index) => {
        const width = widths[index] ?? 0;
        const cell = fitText(row[index] ?? '', width - 6, 9);
        const offset = column.align === 'right' ? width - 4 - textWidth(cell, 9) : 0;
        this.draw(x + offset, this.cursorY, cell, 9, 'regular');
        x += width;
      });
    }
    this.cursorY -= 10;
    return this;
  }

  /** Serialise. Returns a latin1 string: one character is one byte. */
  render(): string {
    const objects: string[] = [];
    const pageCount = this.pages.length;

    // 1 catalog, 2 pages, 3..5 fonts, then two objects per page.
    const firstPageObj = 6;
    const kids = this.pages
      .map((_, index) => `${firstPageObj + index * 2} 0 R`)
      .join(' ');

    objects.push('<< /Type /Catalog /Pages 2 0 R >>');
    objects.push(`<< /Type /Pages /Kids [${kids}] /Count ${pageCount} >>`);
    objects.push(
      '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
    );
    objects.push(
      '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
    );
    objects.push(
      '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>',
    );

    this.pages.forEach((ops, index) => {
      const contentObj = firstPageObj + index * 2 + 1;
      objects.push(
        `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${round(this.options.pageWidth)} ${round(
          this.options.pageHeight,
        )}] /Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents ${contentObj} 0 R >>`,
      );
      const footer = this.footerOps(index + 1, pageCount);
      const stream = [...ops, ...footer].map((op) => op.text).join('\n');
      objects.push(`<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`);
    });

    let out = '%PDF-1.4\n';
    // A binary comment marks the file as binary for transfer agents that would
    // otherwise mangle line endings on the content streams.
    out += '%âãÏÓ\n';
    const offsets: number[] = [];
    objects.forEach((body, index) => {
      offsets.push(out.length);
      out += `${index + 1} 0 obj\n${body}\nendobj\n`;
    });
    const xrefOffset = out.length;
    out += `xref\n0 ${objects.length + 1}\n`;
    out += '0000000000 65535 f \n';
    for (const offset of offsets) {
      out += `${String(offset).padStart(10, '0')} 00000 n \n`;
    }
    out += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R /Info << /Title ${pdfString(
      toWinAnsi(this.options.title),
    )} /Producer (Veyviz Business) >> >>\nstartxref\n${xrefOffset}\n%%EOF\n`;
    return out;
  }

  /** The same bytes, for a file write or a share sheet. */
  toBytes(): Uint8Array {
    const text = this.render();
    const bytes = new Uint8Array(text.length);
    for (let index = 0; index < text.length; index += 1) {
      bytes[index] = text.charCodeAt(index) & 0xff;
    }
    return bytes;
  }

  private footerOps(page: number, total: number): Op[] {
    const y = this.options.margin - 14;
    const ops: Op[] = [];
    const left = this.options.footer ?? '';
    const right = `Page ${page} of ${total}`;
    const encodeAt = (x: number, body: string): void => {
      const encoded = toWinAnsiCounted(body);
      ops.push({
        text: `BT /F3 8 Tf 1 0 0 1 ${round(x)} ${round(y)} Tm ${pdfString(encoded.text)} Tj ET`,
      });
    };
    if (left.length > 0) {
      encodeAt(this.options.margin, left);
    }
    encodeAt(
      this.options.pageWidth - this.options.margin - textWidth(right, 8),
      right,
    );
    return ops;
  }
}

function round(value: number): string {
  return (Math.round(value * 100) / 100).toString();
}
