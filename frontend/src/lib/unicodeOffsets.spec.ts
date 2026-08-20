import { describe, expect, it } from 'vitest'

import { codePointOffsetToUtf16, utf16OffsetToCodePoint } from './unicodeOffsets'

describe('Unicode code-point and UTF-16 offsets', () => {
  it('round-trips Chinese BMP text', () => {
    expect(codePointOffsetToUtf16('甲乙丙', 2)).toBe(2)
    expect(utf16OffsetToCodePoint('甲乙丙', 2)).toBe(2)
  })

  it('counts a non-BMP character as one code point and two UTF-16 units', () => {
    expect(codePointOffsetToUtf16('甲😀乙', 2)).toBe(3)
    expect(utf16OffsetToCodePoint('甲😀乙', 3)).toBe(2)
  })

  it('rejects an offset inside a surrogate pair', () => {
    expect(() => utf16OffsetToCodePoint('甲😀乙', 2)).toThrow('surrogate pair')
  })

  it('rejects out-of-range offsets', () => {
    expect(() => codePointOffsetToUtf16('甲', 2)).toThrow('out of range')
    expect(() => utf16OffsetToCodePoint('甲', -1)).toThrow('out of range')
  })
})
