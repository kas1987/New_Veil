import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'

describe('game client API malformed responses', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('does not throw TypeError when an error body is JSON null', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        statusText: 'Bad Gateway',
        json: async () => null,
      })),
    )

    await expect(api.getState()).rejects.toThrow('Bad Gateway')
  })

  it('uses FastAPI detail strings from error objects', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        statusText: 'Not Found',
        json: async () => ({ detail: 'Unknown NPC: nobody' }),
      })),
    )

    await expect(api.getState()).rejects.toThrow('Unknown NPC: nobody')
  })
})
