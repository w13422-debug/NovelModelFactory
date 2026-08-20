import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  confirmAutoDLHostKey,
  createAutoDLProfile,
  fetchRemoteTask,
  fetchRemoteTasks,
  parseAutoDLSshCommand,
  startToolchainBootstrap,
} from './autodl'

afterEach(() => vi.restoreAllMocks())

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('AutoDL API client', () => {
  it('parses a pasted ssh command through the strict backend endpoint', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      response({
        ok: true,
        data: { host: 'connect.example.com', port: 22440, username: 'root', identity_file: null },
      }),
    )
    await expect(parseAutoDLSshCommand('ssh -p 22440 root@connect.example.com')).resolves.toEqual({
      host: 'connect.example.com',
      port: 22440,
      username: 'root',
      identity_file: null,
    })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/autodl/profiles/parse-ssh',
      expect.objectContaining({ method: 'POST' }),
    )
  })

  it('sends exact host-key confirmation rather than a generic trust switch', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      response({
        ok: true,
        data: {
          endpoint: '[host]:22',
          algorithm: 'ssh-ed25519',
          fingerprint: `SHA256:${'A'.repeat(43)}`,
          state: 'trusted',
          confirmation_required: false,
        },
      }),
    )
    await confirmAutoDLHostKey('profile-1', {
      algorithm: 'ssh-ed25519',
      fingerprint: `SHA256:${'A'.repeat(43)}`,
    })
    const init = fetchMock.mock.calls[0]?.[1]
    expect(JSON.parse(String(init?.body))).toEqual({
      confirmation: 'confirm-exact-host-key',
      expected_algorithm: 'ssh-ed25519',
      expected_fingerprint: `SHA256:${'A'.repeat(43)}`,
    })
  })

  it('does not expect or expose a credential reference in profile responses', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      response({
        ok: true,
        data: {
          id: 'autodl-1',
          name: 'A',
          host: 'host',
          port: 22,
          username: 'root',
          auth_kind: 'password',
          has_credential: true,
        },
      }),
    )
    const profile = await createAutoDLProfile({
      name: 'A',
      host: 'host',
      port: 22,
      username: 'root',
      auth_kind: 'password',
      identity_file: null,
      secret: 'not-returned',
    })
    expect(profile).not.toHaveProperty('credential_ref')
  })

  it('submits the fixed toolchain bootstrap task without a user-provided command', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      response({
        ok: true,
        data: {
          id: 'remote-task-1',
          profile_id: 'profile-1',
          phase: 'bootstrap_toolchain',
          state: 'running',
          queue_seq: 1,
          queue_position: null,
          queue_head_id: null,
          is_queue_head: false,
          active_task_id: 'remote-task-1',
          claimable: false,
        },
      }),
    )
    await expect(startToolchainBootstrap('profile-1')).resolves.toMatchObject({
      id: 'remote-task-1',
      state: 'running',
    })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/autodl/profiles/profile-1/toolchain-bootstrap',
      expect.objectContaining({ method: 'POST', body: '{}' }),
    )
  })

  it('preserves FIFO queue metadata returned by the backend', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      response({
        ok: true,
        data: {
          remote_tasks: [
            {
              id: 'remote-task-queued',
              state: 'queued',
              queue_seq: 7,
              queue_position: 2,
              queue_head_id: 'remote-task-head',
              is_queue_head: false,
              active_task_id: 'remote-task-active',
              claimable: false,
            },
          ],
        },
      }),
    )
    await expect(fetchRemoteTasks('profile-1')).resolves.toEqual([
      expect.objectContaining({ queue_seq: 7, queue_position: 2, claimable: false }),
    ])
  })

  it('lists a profile task history and fetches one task for explicit reconcile', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(
        response({
          ok: true,
          data: { remote_tasks: [{ id: 'remote-task-1', state: 'remote_unknown' }] },
        }),
      )
      .mockResolvedValueOnce(
        response({ ok: true, data: { id: 'remote-task-1', state: 'succeeded' } }),
      )
    await expect(fetchRemoteTasks('profile/1')).resolves.toEqual([
      { id: 'remote-task-1', state: 'remote_unknown' },
    ])
    await expect(fetchRemoteTask('remote-task-1')).resolves.toEqual({
      id: 'remote-task-1',
      state: 'succeeded',
    })
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/autodl/remote-tasks?profile_id=profile%2F1')
    expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/autodl/remote-tasks/remote-task-1')
  })
})
