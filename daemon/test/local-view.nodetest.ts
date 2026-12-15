import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, test } from 'node:test';

import { LocalView } from '../src/drive/localView.js';
import { SyncDatabase } from '../src/engine/db.js';
import { MANAGED_ID } from '../src/engine/types.js';

let dir: string, paired: string, managed: string, stage: string;
let db: SyncDatabase, view: LocalView;
const folder = { uid: 'docs', name: 'Documents', parent: 'root', revision: '', folder: true, mtime: 1, size: 0 };
const file = { uid: 'note', name: 'note.md', parent: 'docs', revision: 'r1', folder: false, mtime: 1, size: 3 };

function agree(pairId: string, relative: string, uid: string, contents?: string): void {
    db.setBaseEntry(pairId, {
        path: relative, type: contents === undefined ? 'folder' : 'file', localMtime: 1, localSize: contents?.length ?? 0,
        localInode: null, localDevice: null, localHash: contents ? createHash('sha1').update(contents).digest('hex') : null,
        remoteUid: uid, remoteRevisionUid: 'r1', remoteHash: null, remoteSize: 0, remoteMtime: 1,
    });
}

beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), 'halyard-view-'));
    paired = path.join(dir, 'my files');
    managed = path.join(dir, 'managed');
    stage = path.join(dir, 'stage');
    await fs.mkdir(paired);
    await fs.mkdir(managed);
    await fs.writeFile(stage, '');
    await fs.writeFile(path.join(paired, file.name), 'one');
    db = new SyncDatabase(path.join(dir, 'db'));
    for (const [id, localPath, remoteUid] of [['pair', paired, 'docs'], [MANAGED_ID, managed, 'root']]) {
        db.insertPair({ id, localPath, remoteUid, remotePath: 'legacy-label', managed: id === MANAGED_ID,
            enabled: true, excludes: ['excluded'], treeEventScopeId: null, eventCursor: null, seeded: true,
            createdAt: 0, lastSyncAt: null });
        db.updatePair(id, { seeded: true });
    }
    agree('pair', file.name, 'note', 'one');
    view = new LocalView(db, 'root', MANAGED_ID, uid => uid !== 'root');
    await view.merge('root', [folder]);
});

afterEach(async () => {
    db.close();
    await fs.rm(dir, { recursive: true, force: true });
});

async function localFile() {
    const [entry] = await view.merge('docs', [file]);
    return { ...entry, parent: 'docs' };
}

test('linked files reuse one local copy, stage edits and leave the agreement for the watcher', async () => {
    const entry = await localFile();
    assert.equal(entry.uid, 'note');
    assert.equal(await view.stage(entry, stage), true);
    assert.equal(await fs.readFile(stage, 'utf8'), 'one');
    await fs.writeFile(stage, 'two');
    const updated = await view.save(entry, stage);
    assert.equal(updated?.uid, 'note');
    assert.notEqual(updated?.revision, entry.revision);
    assert.equal(await fs.readFile(path.join(paired, file.name), 'utf8'), 'two');
    assert.deepEqual(await fs.readdir(managed), []);
    assert.equal(db.getBaseEntry('pair', file.name)?.remoteRevisionUid, 'r1');
    await assert.rejects(view.save(entry, stage), /changed/);
    await assert.rejects(view.trash({ ...updated!, parent: 'docs' }), /sync/);
});

test('managed structural parents show pinned files without pinning online siblings', async () => {
    await fs.writeFile(path.join(managed, 'pinned'), 'one');
    agree(MANAGED_ID, 'pinned', 'pin', 'one');
    const online = { ...file, uid: 'cloud', name: 'cloud', parent: 'root' };
    const pinned = { ...file, uid: 'pin', name: 'pinned', parent: 'root' };
    const entries = await view.merge('root', [folder, online, pinned]);
    assert.equal(entries.length, 3);
    const entry = entries.find(item => item.uid === 'pin')!;
    assert.equal(await view.stage({ ...entry, parent: 'root' }, stage), true);
    assert.equal(await view.stage(online, stage), false);
    assert.equal(await view.mkdir({ parent: 'root', name: 'new' }), null);
    await fs.unlink(path.join(managed, 'pinned'));
    db.deleteBaseEntry(MANAGED_ID, 'pinned');
    await view.merge('root', [folder, online, pinned]);
    assert.equal(await view.stage(pinned, stage), false);
    await assert.rejects(view.save({ ...entry, parent: 'root' }, stage), /changed/);
});

test('pair removal, exclusion edits and stale local writes invalidate old handles', async () => {
    const entry = await localFile();
    await fs.writeFile(path.join(paired, file.name), 'changed');
    await assert.rejects(view.save(entry, stage), /changed/);
    assert.equal(await fs.readFile(path.join(paired, file.name), 'utf8'), 'changed');
    const fresh = await localFile();
    db.updatePair('pair', { excludes: [file.name] });
    await assert.rejects(view.stage(fresh, stage), /changed/);
    db.updatePair('pair', { excludes: [] });
    db.markPairRemoved('pair', true);
    await assert.rejects(view.save(fresh, stage), /changed/);
});

test('no access through symlinks, hard links, temporary files, exclusions or path traversal', async () => {
    const outside = path.join(dir, 'outside');
    await fs.writeFile(outside, 'secret');
    await fs.symlink(outside, path.join(paired, 'link'));
    await fs.link(outside, path.join(paired, 'hard'));
    await fs.writeFile(path.join(paired, 'excluded'), 'hidden');
    await fs.writeFile(path.join(paired, 'in-progress.halyard-part'), 'part');
    assert.deepEqual((await view.merge('docs', [])).map(item => item.name), [file.name]);
    for (const name of ['../outside', '/absolute', '..', 'bad\0name', '.git', 'excluded', 'write.halyard-part']) {
        await assert.rejects(view.mkdir({ parent: 'docs', name }));
    }
    const sub = (await view.mkdir({ parent: 'docs', name: 'safe' }))!;
    await fs.rmdir(path.join(paired, 'safe'));
    await fs.symlink(dir, path.join(paired, 'safe'));
    await assert.rejects(view.mkdir({ parent: sub.uid, name: 'attack' }));
    await assert.rejects(fs.stat(path.join(dir, 'attack')), { code: 'ENOENT' });
    assert.equal(await fs.readFile(outside, 'utf8'), 'secret');
});

test('atomic new files reject Drive and filesystem collisions and can be renamed', async () => {
    const cloud = { ...file, uid: 'cloud', name: 'cloud' };
    await view.merge('docs', [file, cloud]);
    await assert.rejects(view.mkdir({ parent: 'docs', name: 'cloud' }), /changed/);
    const create = { uid: '', name: 'new', parent: 'docs', revision: '' };
    await fs.writeFile(stage, 'test');
    const saved = (await view.save(create, stage))!;
    assert.match(saved.uid, /^local:/);
    await fs.writeFile(stage, 'other');
    await assert.rejects(view.save(create, stage), { code: 'EEXIST' });
    const rename = { ...saved, sourceName: 'new', sourceParent: 'docs', parent: 'docs', name: 'edited' };
    await assert.rejects(view.rename({ ...rename, parent: 'root' }), /Copy/);
    await view.rename(rename);
    assert.equal(await fs.readFile(path.join(paired, 'edited'), 'utf8'), 'test');
    assert.deepEqual((await fs.readdir(paired)).sort(), ['edited', file.name]);
});

test('deletes hide pending local changes, protect pair roots and leave unrelated Drive entries visible', async () => {
    const entry = await localFile();
    await fs.writeFile(path.join(paired, 'excluded'), 'hidden');
    await assert.rejects(view.trash(entry), /at least one/);
    await fs.writeFile(path.join(paired, 'another'), 'kept');
    assert.equal(await view.trash(entry), true);
    await fs.unlink(path.join(paired, 'another'));
    await fs.unlink(path.join(paired, 'excluded'));
    assert.deepEqual(await view.merge('docs', [file]), []);
    await assert.rejects(view.trash(folder), /Manage/);
    await fs.rmdir(paired);
    assert.deepEqual(await view.merge('root', [folder]), [folder]);
    await assert.rejects(fs.stat(paired), { code: 'ENOENT' });
});

test('a newly downloaded pin is available inside an already open online folder', async () => {
    db.updatePair(MANAGED_ID, { seeded: false });
    const archive = { ...folder, uid: 'archive', name: 'Archive' };
    const online = { ...file, parent: 'archive', uid: 'pin' };
    await view.merge('root', [archive]);
    assert.deepEqual(await view.merge('archive', [online]), [online]);
    await fs.mkdir(path.join(managed, 'Archive'));
    await fs.writeFile(path.join(managed, 'Archive', file.name), 'one');
    agree(MANAGED_ID, 'Archive', 'archive');
    agree(MANAGED_ID, 'Archive/' + file.name, 'pin', 'one');
    db.updatePair(MANAGED_ID, { seeded: true });
    const [available] = await view.merge('archive', [online]);
    assert.equal(await view.stage({ ...available, parent: 'archive' }, stage), true);
    assert.equal(await fs.readFile(stage, 'utf8'), 'one');
});

test('GTK scratch files can replace a synced document without exposing other ignored files', async () => {
    const entry = await localFile();
    await fs.writeFile(path.join(paired, '.goutputstream-OTHER'), 'private');
    const scratch = { uid: '', name: '.goutputstream-ABC123', parent: 'docs', revision: '' };
    await fs.writeFile(stage, 'edited');
    await assert.rejects(view.save({ ...scratch, name: '.goutputstream-OTHER' }, stage), { code: 'EEXIST' });
    const saved = (await view.save(scratch, stage))!;
    const names = (await view.merge('docs', [file])).map(item => item.name);
    assert.deepEqual(names.sort(), [scratch.name, file.name]);
    await view.rename({ ...saved, sourceName: scratch.name, sourceParent: 'docs', parent: 'docs',
        name: file.name, target: entry.uid, targetRevision: entry.revision });
    assert.equal(await fs.readFile(path.join(paired, file.name), 'utf8'), 'edited');
    assert.equal(await fs.readFile(path.join(paired, '.goutputstream-OTHER'), 'utf8'), 'private');
    assert.deepEqual((await view.merge('docs', [file])).map(item => item.name), [file.name]);
});

test('an old confirmation cannot move from managed storage to a linked pair or follow a retarget', async () => {
    const cloud = { ...file, name: 'cloud', uid: 'cloud' };
    await view.merge('docs', [file, cloud]);
    view.validateOwner('note', 'pair');
    view.validateOwner('cloud', 'pair');
    assert.throws(() => view.validateOwner('cloud', MANAGED_ID), /changed/);
    db.updatePair('pair', { localPath: path.join(dir, 'other') });
    assert.throws(() => view.validateOwner('note', 'pair'), /changed/);
    assert.throws(() => view.validateOwner('cloud', 'pair'), /changed/);
});

test('an editor can replace an offline pin directly inside an online-only folder', async () => {
    await fs.writeFile(path.join(managed, 'pinned'), 'one');
    agree(MANAGED_ID, 'pinned', 'pin', 'one');
    const pinned = { ...file, uid: 'pin', name: 'pinned', parent: 'root' };
    const online = { ...file, uid: 'online', name: 'online', parent: 'root' };
    const [entry] = await view.merge('root', [pinned, online]);
    const scratch = { uid: '', name: '.goutputstream-XYZ', parent: 'root', revision: '' };
    await fs.writeFile(stage, 'edited');
    const saved = (await view.save(scratch, stage))!;
    const rename = { ...saved, sourceName: scratch.name, sourceParent: 'root', parent: 'root' };
    await assert.rejects(view.rename({ ...rename, name: online.name, target: online.uid,
        targetRevision: online.revision }), /offline/);
    await view.rename({ ...rename, name: pinned.name, target: entry.uid, targetRevision: entry.revision });
    assert.equal(await fs.readFile(path.join(managed, 'pinned'), 'utf8'), 'edited');
});

test('sharing maps a synced local revision and rejects edits and pending uploads', async () => {
    const entry = await localFile();
    const base = db.getBaseEntry('pair', file.name)!;
    db.setBaseEntry('pair', { ...base, localMtime: entry.mtime });
    assert.equal(await view.sharingRevision(entry), 'r1');
    await fs.writeFile(path.join(paired, file.name), 'new content');
    await assert.rejects(view.sharingRevision(entry), /changed/);
    await assert.rejects(view.sharingRevision(await localFile()), /sync/);
});
