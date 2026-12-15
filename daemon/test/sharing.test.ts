import { expect, test } from 'bun:test';
import { MemberRole, type ShareResult, type ShareNodeSettings, type UnshareNodeSettings } from '@protontech/drive-sdk';
import { sharing } from '../src/drive/sharing.js';
import { parseStorage } from '../src/drive/storage.js';

function fixture() {
    const info = {
        editorsCanShare: false,
        members: [{ inviteeEmail: 'User@example.org', role: MemberRole.Viewer }],
        protonInvitations: [],
        nonProtonInvitations: [{ inviteeEmail: 'external@example.org', role: MemberRole.Editor }],
        urlAccess: { role: MemberRole.Editor, customPassword: 'sample', url: 'https://example.org/#fragment',
            expirationTime: new Date('2099-05-02T10:00:00Z') },
    } as unknown as ShareResult;
    const calls: unknown[] = [];
    const client = {
        async getSharingInfo() { return info; },
        async shareNode(uid: unknown, settings: ShareNodeSettings) { calls.push(['share', uid, settings]); return info; },
        async unshareNode(uid: unknown, settings?: UnshareNodeSettings) { calls.push(['remove', uid, settings]); return info; },
    };
    return { client, info, calls, run: (input: unknown, validate = () => {}) => sharing(client, 'doc', input, validate) };
}

test('sharing only touches the selected grant, preserves invitation status and uses canonical addresses', async () => {
    const { run, calls, info } = fixture();
    const state = await run({ action: 'read' });
    expect(state.people.map(p => p.status)).toEqual(['member', 'external']);
    await run({ action: 'disable' });
    await run({ action: 'remove', email: 'user@example.org' });
    await run({ action: 'role', email: 'external@example.org', role: 'viewer' });
    await run({ action: 'invite', email: 'new@example.org', role: 'editor' });
    await run({ action: 'enable' });
    delete info.urlAccess;
    await run({ action: 'enable' });
    expect(calls).toEqual([
        ['remove', 'doc', { urlAccess: 'remove' }],
        ['remove', 'doc', { users: ['User@example.org'] }],
        ['share', 'doc', { users: [{ email: 'external@example.org', role: 'viewer' }] }],
        ['share', 'doc', { users: [{ email: 'new@example.org', role: 'editor' }] }],
        ['share', 'doc', { urlAccess: { role: 'viewer' } }],
    ]);
});

test('password and expiry edits keep the other protection and existing link role', async () => {
    const { run, calls, info } = fixture();
    await run({ action: 'password', value: null });
    await run({ action: 'expiry', value: null });
    expect(calls).toEqual([
        ['share', 'doc', { urlAccess: { role: 'editor', customPassword: undefined, expiration: info.urlAccess!.expirationTime } }],
        ['share', 'doc', { urlAccess: { role: 'editor', customPassword: 'sample', expiration: undefined } }],
    ]);
});

test('invalid requests, revoked mount and stale recipients never write', async () => {
    const { run, calls } = fixture();
    for (const request of [null, {}, { action: 'expiry', value: '2099-02-31T00:00:00Z' },
        { action: 'expiry', value: '2000-01-01T00:00:00Z' }, { action: 'password', value: '' },
        { action: 'invite', email: 'bad', role: 'viewer' }, { action: 'invite', email: 'new@example.org', role: 'admin' },
        { action: 'role', email: 'gone@example.org', role: 'viewer' }, { action: 'remove' }]) {
        await expect(run(request)).rejects.toThrow();
    }
    await expect(run({ action: 'disable' }, () => { throw new Error('signed out'); })).rejects.toThrow('signed out');
    expect(calls).toEqual([]);
});

test('a mutation settling after sign-out cannot return the link or password', async () => {
    for (const action of ['password', 'disable']) {
        const { client, info, run } = fixture();
        const started = Promise.withResolvers<void>();
        const pending = Promise.withResolvers<typeof info>();
        client.shareNode = client.unshareNode = () => {
            started.resolve();
            return pending.promise;
        };
        const session = new AbortController();
        const result = run({ action, value: 'new' }, () => session.signal.throwIfAborted());
        await started.promise;
        session.abort(new Error('signed out'));
        pending.resolve(info);
        await expect(result).rejects.toThrow('signed out');
    }
});

test('account usage includes other products on shared plans and only Drive on split plans', () => {
    const User = { UsedSpace: 70, MaxSpace: 100, ProductUsedSpace: { Drive: 10 } };
    expect(parseStorage({ User })).toEqual({ used: 70, total: 100, split: false });
    expect(parseStorage({ User: { ...User, MaxBaseSpace: 50, UsedDriveSpace: 60, MaxDriveSpace: 55 } }))
        .toEqual({ used: 60, total: 55, split: true });
    for (const invalid of [null, {}, { MaxSpace: 0, UsedSpace: 0 }, { ...User, UsedSpace: -1 },
        { ...User, MaxBaseSpace: 10 }, { ...User, MaxSpace: '100' }]) {
        expect(() => parseStorage({ User: invalid })).toThrow();
    }
});
