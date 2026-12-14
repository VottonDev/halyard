// Offline. From daemon/ run:
// node scripts/build.mjs --entry=scripts/profile-sync.mjs --out=dist/profile-sync.cjs
// node dist/profile-sync.cjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DriveEventType, NodeType } from '@protontech/drive-sdk';
import { SyncDatabase } from '../src/engine/db.js';
import { scanLocal } from '../src/engine/localScan.js';
import { RemoteTree } from '../src/engine/remote.js';

async function measure(label, operation) {
    const times = [];
    for (let i = 0; i < 10; i++) {
        const start = performance.now();
        await operation();
        if (i) times.push(performance.now() - start);
    }
    times.sort((a, b) => a - b);
    console.log(label, times[4].toFixed(3), 'ms median');
}

async function profile(root, db) {
    const pair = { id: 'p', remoteUid: 'root', remotePath: '/', localPath: root, enabled: true,
        excludes: ['*.tmp'], treeEventScopeId: 'scope', eventCursor: '0', seeded: true,
        createdAt: 0, lastSyncAt: null };
    db.insertPair(pair);
    const folders = 100;
    const count = 10000;
    db.transaction(() => {
        for (let i = 0; i < folders + count; i++) {
            const folder = i < folders;
            const name = (folder ? 'dir-' : 'file-') + i;
            const parentUid = folder ? 'root' : 'dir-' + (i % folders);
            if (folder) fs.mkdirSync(path.join(root, name));
            else fs.writeFileSync(path.join(root, parentUid, name), '');
            db.upsertRemoteNode(pair.id, { uid: name, name, parentUid, type: folder ? 'folder' : 'file',
                revisionUid: null, hash: null, size: 0, mtime: 0, trashed: false });
        }
    });
    let cursor = 0;
    const tree = new RemoteTree(db, {
        async *iterateEvents() {
            yield { type: DriveEventType.NodeUpdated, nodeUid: 'file-100', parentNodeUid: 'dir-0',
                eventId: String(++cursor) };
        },
        async getNode(uid) {
            return { uid, parentUid: 'dir-0', name: { ok: true, value: uid }, type: NodeType.File,
                modificationTime: new Date(cursor) };
        },
    }, pair);
    async function pull() {
        tree.setPair(pair);
        assert.ok((await tree.pull()).changed);
        pair.eventCursor = String(cursor);
    }
    async function scan() {
        assert.equal((await scanLocal(root)).size, count + folders);
    }
    await measure('One file event', pull);
    await measure('Local scan', scan);
    await measure('Event + scan + remote snapshot', async () => {
        await pull();
        await scan();
        const remote = tree.snapshot();
        assert.equal(remote.size, count + folders);
        assert.equal(remote.get('dir-0/file-100').mtime, cursor);
    });
}

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'halyard-profile-'));
const db = new SyncDatabase(path.join(dir, 'sync.sqlite'));
const root = path.join(dir, 'local');
fs.mkdirSync(root);
profile(root, db).finally(() => {
    db.close();
    fs.rmSync(dir, { recursive: true, force: true });
});
