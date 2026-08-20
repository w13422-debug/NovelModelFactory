import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import Mf1EvidencePopover from './Mf1EvidencePopover.vue'

const anchor = {
  document_id: 'doc-1',
  paragraph_id: 'paragraph-1',
  char_start: 12,
  char_end: 18,
  source_quote: '逐字证据',
  binding_ordinal: 2,
} as const

const global = {
  stubs: {
    NPopover: { template: '<div><slot name="trigger"/><slot/></div>' },
    NButton: { template: '<button><slot/></button>' },
  },
}

describe('MF-1B evidence popover', () => {
  it('disables an empty evidence trigger without a router dependency', () => {
    const wrapper = mount(Mf1EvidencePopover, { global })
    expect(wrapper.find('button').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('证据 0 条')
  })

  it('renders exact coordinates and emits the complete anchor', async () => {
    const wrapper = mount(Mf1EvidencePopover, {
      props: { evidence: [anchor], triggerText: '查看证据' },
      global,
    })
    expect(wrapper.text()).toContain('文档 doc-1 · 字符 [12, 18)')
    expect(wrapper.text()).toContain('逐字证据')
    await wrapper.findAll('button').find((button) => button.text() === '查看原文并高亮')!.trigger('click')
    expect(wrapper.emitted('open-evidence')).toEqual([[anchor]])
  })
})
