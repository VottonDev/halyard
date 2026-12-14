import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, test } from 'node:test';

import { SyncDatabase } from '../src/engine/db.js';
import { fillRequiredHashes, scanLocal } from '../src/engine/localScan.js';
import { reconcile } from '../src/engine/reconcile.js';
import { applyAvailability } from '../src/engine/sparse.js';
import { MANAGED_ID, type Pair, type RemoteItem } from '../src/engine/types.js';

let directory: string;
let db: SyncDatabase;
let pair: Pair;
let remote: Map<string, RemoteItem>;

beforeEach(() => {
    directory = fs.mkdtempSync(path.join(os.tmpdir(), 'halyard-sparse-'));
    db = new SyncDatabase(path.join(directory, 'sync.sqlite'));
    pair = { id: MANAGED_ID, managed: true, localPath: path.join(directory, 'files'), remoteUid: 'root',
        remotePath: 'My Files', enabled: true, excludes: [], treeEventScopeId: null, eventCursor: null,
        seeded: true, createdAt: 0, lastSyncAt: null };
    db.insertPair(pair);
    fs.mkdirSync(pair.localPath);
    remote = new Map();
});

afterEach(() => {
    db.close();
    fs.rmSync(directory, { recursive: true, force: true });
});

function file(relative: string): string {
    return path.join(pair.localPath, relative);
}

function add(relative: string, text?: string, synced = false, uid = relative): void {
    const folder = text === undefined;
    const item: RemoteItem = {
        path: relative, uid, parentUid: path.dirname(relative) === '.' ? 'root' : path.dirname(relative),
        type: folder ? 'folder' : 'file', revisionUid: folder ? null : uid + '-r1',
        hash: folder ? null : createHash('sha1').update(text).digest('hex'),
        size: folder ? 0 : Buffer.byteLength(text), mtime: 1, trashed: false,
    };
    remote.set(relative, item);
    if (!synced) return;
    if (folder) fs.mkdirSync(file(relative));
    else fs.writeFileSync(file(relative), text);
    const stat = fs.statSync(file(relative));
    db.setBaseEntry(pair.id, {
        path: relative, type: item.type, localMtime: Math.floor(stat.mtimeMs), localSize: item.size,
        localInode: stat.ino, localDevice: stat.dev, localHash: item.hash, remoteUid: item.uid,
        remoteRevisionUid: item.revisionUid, remoteHash: item.hash, remoteSize: item.size, remoteMtime: 1,
    });
}

async function actions() {
    const view = { local: await scanLocal(pair.localPath), remote: new Map(remote), base: db.getBase(pair.id) };
    await applyAvailability(pair, db, view);
    await fillRequiredHashes(pair.localPath, view.local, view.base, view.remote);
    return reconcile({ ...view, now: 0 }).actions;
}

test('a file pin overrides two online ancestors and does not pin its sibling', async () => {
    add('docs');
    add('docs/archive');
    add('docs/archive/a', 'A');
    add('docs/archive/b', 'B');
    db.setAvailability(pair.id, 'docs/archive/a', 'offline');
    assert.deepEqual(await actions(), [
        { kind: 'createLocalFolder', path: 'docs' },
        { kind: 'createLocalFolder', path: 'docs/archive' },
        { kind: 'download', path: 'docs/archive/a', remoteUid: 'docs/archive/a', revisionUid: 'docs/archive/a-r1' },
    ]);
    db.setAvailability(pair.id, 'docs/archive/a', 'automatic');
    assert.deepEqual(await actions(), []);
});

test('root pin preserves descendant overrides, ignores internal files and defers to disabled pairs', async () => {
    add('docs');
    add('docs/local', 'A');
    add('docs/.halyard-part', 'B');
    add('photos');
    add('photos/first', 'C');
    add('work');
    add('work/important', 'D');
    db.insertPair({ ...pair, id: 'p', managed: false, enabled: false, remoteUid: 'work', localPath: directory });
    db.setAvailability(pair.id, 'root', 'offline');
    db.setAvailability(pair.id, 'photos', 'online');
    db.setAvailability(pair.id, 'work/important', 'offline');
    assert.deepEqual(await actions(), [
        { kind: 'createLocalFolder', path: 'docs' },
        { kind: 'download', path: 'docs/local', remoteUid: 'docs/local', revisionUid: 'docs/local-r1' },
    ]);
});

test('release removes only clean local copies and never trashes the Drive original, even after restart', async () => {
    add('docs', undefined, true);
    add('docs/archive', undefined, true);
    add('docs/archive/a', 'A', true);
    add('docs/archive/b', 'B', true);
    db.setAvailability(pair.id, 'docs/archive/b', 'offline');
    assert.deepEqual(await actions(), []);
    assert.deepEqual(fs.readdirSync(file('docs/archive')), ['b']);
    assert.equal(db.getBaseEntry(pair.id, 'docs/archive/a'), undefined);
    db.close();
    db = new SyncDatabase(path.join(directory, 'sync.sqlite'));
    assert.deepEqual(await actions(), []);
    db.setAvailability(pair.id, 'docs/archive/b', 'automatic');
    assert.deepEqual(await actions(), []);
    assert.equal(db.getBase(pair.id).size, 0);
    assert.deepEqual(fs.readdirSync(pair.localPath), []);
    db.setAvailability(pair.id, 'root', 'offline');
    assert.deepEqual((await actions()).map(a => a.kind), ['createLocalFolder', 'createLocalFolder', 'download', 'download']);
});

test('a linked pair defaults to offline and only its own explicit rules can release a local file', async () => {
    pair = { ...pair, id: 'computer', managed: false };
    db.insertPair(pair);
    add('a', 'A', true);
    add('b', 'B', true);
    db.setAvailability(MANAGED_ID, 'root', 'online');
    assert.deepEqual(await actions(), []);
    assert.equal(fs.readFileSync(file('a'), 'utf8'), 'A');
    db.setAvailability(pair.id, 'a', 'online');
    assert.deepEqual(await actions(), []);
    assert.deepEqual(fs.readdirSync(pair.localPath), ['b']);
});

test('an edited copy stays in the merge and uploads before release', async () => {
    add('docs', undefined, true);
    add('docs/note', 'initial', true);
    fs.writeFileSync(file('docs/note'), 'unsynced');
    assert.deepEqual(await actions(), [{ kind: 'upload', path: 'docs/note', existingRemoteUid: 'docs/note' }]);
    assert.equal(fs.readFileSync(file('docs/note'), 'utf8'), 'unsynced');
    assert.ok(db.getBaseEntry(pair.id, 'docs/note'));
});

test('a missing local parent cannot trash an unselected descendant', async () => {
    add('docs', undefined, true);
    add('docs/hidden', 'hidden');
    add('keep', 'keep', true);
    db.setAvailability(pair.id, 'root', 'offline');
    db.setAvailability(pair.id, 'docs/hidden', 'online');
    fs.rmdirSync(file('docs'));
    assert.deepEqual(await actions(), [{ kind: 'createLocalFolder', path: 'docs' }]);
});

test('a remote rename follows UID, including an inherited move into online-only storage', async () => {
    add('old', 'A', true, 'id');
    remote.delete('old');
    add('archive');
    add('archive/new', 'A', false, 'id');
    assert.deepEqual(await actions(), [
        { kind: 'moveLocal', from: 'old', to: 'archive/new' },
        { kind: 'createLocalFolder', path: 'archive' },
    ]);
    db.setAvailability(pair.id, 'id', 'offline');
    assert.equal((await actions())[0].kind, 'moveLocal');
});

test('local rename in an online subtree still moves the original remote node', async () => {
    add('old', 'A', true);
    fs.renameSync(file('old'), file('new'));
    assert.deepEqual(await actions(), [{ kind: 'moveRemote', from: 'old', to: 'new', remoteUid: 'old' }]);
});

test('a new linked pair cannot swallow an unsynced managed edit', async () => {
    add('docs', undefined, true);
    add('docs/note', 'initial', true);
    fs.writeFileSync(file('docs/note'), 'unsynced');
    db.insertPair({ ...pair, id: 'p', managed: false, remoteUid: 'docs', localPath: directory });
    await assert.rejects(actions(), /before linking/);
    assert.equal(fs.readFileSync(file('docs/note'), 'utf8'), 'unsynced');
});

test('a failed unlink after the durable change leaves a recoverable local copy', async t => {
    add('a', 'A', true);
    const original = db.deleteBaseRow.bind(db);
    t.mock.method(db, 'deleteBaseRow', (id: string, name: string) => {
        original(id, name);
        throw new Error('simulated interruption');
    });
    await assert.rejects(actions(), /simulated interruption/);
    assert.equal(fs.readFileSync(file('a'), 'utf8'), 'A');
    assert.deepEqual(await actions(), [{ kind: 'refreshBase', path: 'a' }]);
});

test('a same-size edit with the old timestamp is uploaded rather than released', async () => {
    add('a', 'AAA', true);
    const agreed = db.getBaseEntry(pair.id, 'a')!;
    fs.writeFileSync(file('a'), 'BBB');
    db.setBaseEntry(pair.id, { ...agreed, localMtime: Math.floor(fs.statSync(file('a')).mtimeMs) });
    assert.deepEqual(await actions(), [{ kind: 'upload', path: 'a', existingRemoteUid: 'a' }]);
    assert.equal(fs.readFileSync(file('a'), 'utf8'), 'BBB');
});

test('a new local file in an unselected directory uses the real remote parent', async () => {
    add('docs', undefined, true);
    add('docs/archive', undefined, true);
    add('docs/archive/hidden', 'hidden');
    fs.writeFileSync(file('docs/archive/new'), 'new');
    assert.deepEqual(await actions(), [{ kind: 'upload', path: 'docs/archive/new', existingRemoteUid: null }]);
});

test('unresolved conflicts protect both copies until resolved', async () => {
    add('a', 'A', true);
    add('copy', 'B', true);
    db.insertConflict({ id: 'c', pairId: pair.id, path: 'a', keptCopyPath: 'copy',
        kind: 'bothModified', detectedAt: 1, localModifiedAt: 0, remoteModifiedAt: 0 });
    assert.deepEqual(await actions(), []);
    assert.equal(fs.readFileSync(file('a'), 'utf8'), 'A');
    assert.equal(fs.readFileSync(file('copy'), 'utf8'), 'B');
    db.deleteConflict('c');
    assert.deepEqual(await actions(), []);
    assert.deepEqual(fs.readdirSync(pair.localPath), []);
});

test('a previous online setting never becomes a deletion after a downgrade or rule reset', async () => {
    pair = { ...pair, id: 'computer', managed: false };
    db.insertPair(pair);
    add('docs', undefined, true);
    add('docs/one', 'one', true);
    add('docs/two', 'two', true);
    db.setAvailability(pair.id, 'root', 'online');
    assert.deepEqual(await actions(), []);
    assert.deepEqual(fs.readdirSync(pair.localPath), []);
    db.clearAvailability(pair.id);
    assert.deepEqual((await actions()).map(a => a.kind), ['createLocalFolder', 'download', 'download']);
});

test('folder replacement keeps the local edit out of a hidden subtree', async () => {
    add('docs', undefined, true);
    add('docs/hidden', 'hidden');
    fs.rmdirSync(file('docs'));
    fs.writeFileSync(file('docs'), 'new');
    const plan = await actions();
    assert.deepEqual(plan.map(a => a.kind), ['moveLocal', 'createLocalFolder', 'upload']);
    assert.equal(fs.readFileSync(file('docs'), 'utf8'), 'new');
});

test('a missing partial directory cannot trash the selected or hidden children', async () => {
    add('docs', undefined, true);
    add('docs/visible', 'A', true);
    add('docs/hidden', 'B');
    add('other', 'C', true);
    db.setAvailability(pair.id, 'docs/visible', 'offline');
    db.setAvailability(pair.id, 'other', 'offline');
    fs.rmSync(file('docs'), { recursive: true });
    assert.deepEqual((await actions()).map(a => a.kind), ['createLocalFolder', 'download']);
    assert.ok(db.getBaseEntry(pair.id, 'docs/visible'));
});

test('an edit during the database write survives and keeps its previous agreement', async t => {
    add('note', 'original', true);
    const original = db.deleteBaseRow.bind(db);
    t.mock.method(db, 'deleteBaseRow', (id: string, name: string) => {
        original(id, name);
        fs.writeFileSync(file('note'), 'changed');
    });
    await assert.rejects(actions(), /changed while/);
    assert.equal(fs.readFileSync(file('note'), 'utf8'), 'changed');
    assert.ok(db.getBaseEntry(pair.id, 'note'));
    assert.deepEqual(await actions(), [{ kind: 'upload', path: 'note', existingRemoteUid: 'note' }]);
});

test('a conflict folder protects all its local descendants until resolution', async () => {
    add('docs', undefined, true);
    add('docs/note', 'note', true);
    db.insertConflict({ id: 'c', pairId: pair.id, path: 'docs', keptCopyPath: 'other',
        kind: 'bothModified', detectedAt: 1, localModifiedAt: 0, remoteModifiedAt: 0 });
    assert.deepEqual(await actions(), []);
    assert.equal(fs.readFileSync(file('docs/note'), 'utf8'), 'note');
});
