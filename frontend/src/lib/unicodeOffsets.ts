export function codePointOffsetToUtf16(text: string, codePointOffset: number): number {
  if (!Number.isInteger(codePointOffset) || codePointOffset < 0) {
    throw new RangeError('code point offset must be a non-negative integer')
  }
  const codePoints = Array.from(text)
  if (codePointOffset > codePoints.length) throw new RangeError('code point offset is out of range')
  return codePoints.slice(0, codePointOffset).join('').length
}

export function utf16OffsetToCodePoint(text: string, utf16Offset: number): number {
  if (!Number.isInteger(utf16Offset) || utf16Offset < 0 || utf16Offset > text.length) {
    throw new RangeError('UTF-16 offset is out of range')
  }
  if (
    utf16Offset > 0 &&
    utf16Offset < text.length &&
    /[\uD800-\uDBFF]/.test(text[utf16Offset - 1]) &&
    /[\uDC00-\uDFFF]/.test(text[utf16Offset])
  ) {
    throw new RangeError('UTF-16 offset falls inside a surrogate pair')
  }
  return Array.from(text.slice(0, utf16Offset)).length
}
