import { describe, expect, it } from 'vitest'
import { pathSegment } from '../path'

describe('pathSegment', () => {
  it.each(['.', '..', '%2e%2e', '../export', '..\\export', '/', './', '../', 'x?y=1', 'x#y'])(
    'keeps %j inside its own segment once the server decodes the path',
    (id) => {
      const url = new URL(`http://api.test/tokens/${pathSegment(id)}/revoke`)
      expect(decodeURIComponent(url.pathname)).toMatch(/^\/tokens\/[^/]+\/revoke$/)
      expect(url.search + url.hash).toBe('')
    },
  )

  it('leaves a UUID unchanged', () => {
    const id = 'aaaa1111-bbbb-2222-cccc-333333333333'
    expect(pathSegment(id)).toBe(id)
  })
})
