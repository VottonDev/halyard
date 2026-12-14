// Offline only. Bundle with scripts/build.mjs to use the same SDK as the daemon.
// From daemon/:
// node scripts/build.mjs --entry=scripts/profile-mount.mjs --out=dist/profile-mount.cjs
// node --cpu-prof --cpu-prof-dir=dist dist/profile-mount.cjs
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

async function measure(label, count, operation) {
    const timings = [];
    for (let i = 0; i <= count; i++) {
        const start = performance.now();
        await operation();
        if (i) timings.push(performance.now() - start);
    }
    timings.sort((a, b) => a - b);
    console.log(label, timings[Math.floor(count / 2)].toFixed(3), 'ms median');
}

async function profile(directory) {
    process.env.XDG_DATA_HOME = process.env.XDG_CACHE_HOME = directory;
    const { DriveMount } = await import('../src/drive/mount.js');
    const { SyncDatabase } = await import('../src/engine/db.js');
    const { createCaches } = await import('../src/drive/caches.js');
    const { NodeType, DriveEventType } = await import('@protontech/drive-sdk');
    const { entitiesCache } = createCaches(async () => Buffer.alloc(32).toString('base64'));
    const db = new SyncDatabase();
    const ids = Array.from({ length: 10000 }, (_, i) => 'file-' + i);
    const root = 'fixture';
    const events = [];
    let lists = 0;
    let fetched = 0;
    const client = {
        async getMyFilesRootFolder() { return { uid: root, treeEventScopeId: root }; },
        async *iterateEvents(scope, cursor) {
            if (!cursor) yield { type: DriveEventType.FastForward, eventId: '0' };
            else yield* events.slice(Number(cursor));
        },
        async *iterateFolderChildrenNodeUids() { lists++; yield* ids; },
        async *iterateNodes(uids) {
            for (const uid of uids) {
                fetched++;
                yield { uid, parentUid: root, name: { ok: true, value: uid + '.txt' },
                    activeRevision: { uid: 'rev-' + events.length, claimedSize: 1234 },
                    modificationTime: new Date(0), type: NodeType.File };
            }
        },
    };
    const session = {
        getClient: () => client, refreshNodes: async () => {},
        async mountMetadata(key, value) {
            if (value !== undefined) return entitiesCache.setEntity(key, JSON.stringify(value));
            try { return JSON.parse(await entitiesCache.getEntity(key)); } catch { return undefined; }
        },
    };
    for (let i = 0; i <= 16; i++) {
        db.insertPair({ id: i ? 'pair-' + i : 'managed-offline', managed: !i, enabled: true,
            localPath: path.join(directory, 'folder-' + i), remoteUid: i ? 'folder-' + i : root,
            remotePath: '/', excludes: ['*.tmp'], createdAt: 0, lastSyncAt: null,
            treeEventScopeId: null, eventCursor: null });
    }
    const mount = new DriveMount(session, { db, watched: true });
    let token;
    const call = (op, args) => mount.request({ op, token, parent: root, ...args }, () => []);
    try {
        token = (await call('start')).token;
        const listing = await call('list');
        assert.equal(listing.entries.length, ids.length);
        await measure('Full cached listing + JSON', 9, async () => JSON.stringify(await call('list')));
        const event = uid => events.push({ type: DriveEventType.NodeUpdated, nodeUid: uid,
            parentNodeUid: uid.startsWith('file-') ? root : 'elsewhere', eventId: String(events.length + 1) });
        for (let n = 0; n < 4000; n++) event('unrelated-' + n);
        await mount.events(root);
        await measure('1000 unchanged opens after 4000 events', 5, async () => {
            for (let i = 0; i < 1000; i++) assert.ok((await call('list', { version: listing.version })).unchanged);
        });
        await measure('One edit + listing', 7, async () => {
            event(ids[0]);
            await mount.events(root);
            await call('list');
        });
        db.setAvailability('managed-offline', root, 'offline');
        await measure('Pending listing + JSON', 9, async () => JSON.stringify(await call('list')));
        await measure('1000 individual status requests', 5, async () => {
            for (const uid of ids.slice(0, 1000)) await call('status', { uid, parent: undefined });
        });
        assert.equal(lists, 1);
        assert.equal(fetched, 10008);
        // A snapshot older than the event history requires a fresh listing.
        for (let n = 0; n < 4097; n++) event('expired-' + n);
        await mount.events(root);
        await call('list');
        assert.equal(lists, 2);
    } finally {
        await mount.stop();
        db.close();
    }
}

async function main() {
    const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'halyard-profile-'));
    try { await profile(directory); } finally { await fs.rm(directory, { recursive: true, force: true }); }
}

void main();
