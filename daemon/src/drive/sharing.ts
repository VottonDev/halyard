import { MemberRole, type ProtonDriveClient, type ShareResult } from '@protontech/drive-sdk';

function people(info?: ShareResult) {
    return [
        ...(info?.members ?? []).map(person => ({ person, status: 'member' })),
        ...(info?.protonInvitations ?? []).map(person => ({ person, status: 'invited' })),
        ...(info?.nonProtonInvitations ?? []).map(person => ({ person, status: 'external' })),
    ].map(({ person, status }) => ({ email: person.inviteeEmail, role: person.role, status }));
}

function snapshot(info?: ShareResult) {
    const link = info?.urlAccess;
    return {
        people: people(info),
        link: link ? { url: link.url, role: link.role, password: link.customPassword ?? null,
            expires: link.expirationTime?.toISOString() ?? null } : null,
    };
}

function editable(role: unknown): role is MemberRole.Editor | MemberRole.Viewer {
    return role === MemberRole.Viewer || role === MemberRole.Editor;
}

type SharingClient = Pick<ProtonDriveClient, 'getSharingInfo' | 'shareNode' | 'unshareNode'>;

export async function sharing(client: SharingClient, uid: string, input: unknown, validate: () => void) {
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('Invalid sharing request.');
    const { action, email, role, value } = input as Record<string, unknown>;
    const mutation = async (pending: Promise<ShareResult | undefined>) => {
        const result = await pending;
        validate();
        return snapshot(result);
    };
    const info = await client.getSharingInfo(uid);
    validate();
    const link = info?.urlAccess;
    switch (action) {
        case 'read': return snapshot(info);
        case 'enable':
            if (link) return snapshot(info);
            return mutation(client.shareNode(uid, { urlAccess: { role: MemberRole.Viewer } }));
        case 'disable':
            if (!link) return snapshot(info);
            return mutation(client.unshareNode(uid, { urlAccess: 'remove' }));
        case 'password':
        case 'expiry': {
            if (!link || !editable(link.role)) throw new Error('Reload sharing to check this link.');
            // The SDK replaces both fields, even when only one was edited.
            let customPassword = link.customPassword;
            let expiration = link.expirationTime;
            if (action === 'password') {
                if (value !== null && (typeof value !== 'string' || !value.trim() || value.length > 255)) {
                    throw new Error('Enter a password of up to 255 characters.');
                }
                customPassword = value ?? undefined;
            } else if (value === null) expiration = undefined;
            else {
                if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) ||
                    !Number.isFinite(Date.parse(value)) || new Date(value).toISOString() !== value.replace('Z', '.000Z')) {
                    throw new Error('Choose a valid expiry date.');
                }
                expiration = new Date(value);
            }
            if (expiration && expiration.getTime() <= Date.now()) throw new Error('Change or remove the expired date first.');
            return mutation(client.shareNode(uid, { urlAccess: { role: link.role, customPassword, expiration } }));
        }
        case 'invite':
        case 'role':
        case 'remove': {
            if (typeof email !== 'string' || email.length > 254 || !/^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$/u.test(email)) {
                throw new Error('Enter one email address.');
            }
            const person = people(info).find(p => p.email.toLowerCase() === email.toLowerCase());
            if (action === 'invite' && person) throw new Error('This person already has access or an invitation.');
            if (action !== 'invite' && (!person || !editable(person.role))) throw new Error('Reload sharing to check access.');
            if (action === 'remove') return mutation(client.unshareNode(uid, { users: [person!.email] }));
            if (!editable(role)) throw new Error('Choose Viewer or Editor.');
            return mutation(client.shareNode(uid, { users: [{ email: person?.email ?? email, role }] }));
        }
        default: throw new Error('Invalid sharing request.');
    }
}
