import { NodeType, type NodeEntity } from '@protontech/drive-sdk';
import { randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import { constants } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Readable, Writable } from 'node:stream';
import { finished } from 'node:stream/promises';
import { dataDir } from '../config.js';
import { mediaTypeFor } from '../engine/execute.js';
import { AvailabilityView, type OfflineBindings } from './availability.js';
import { sharing } from './sharing.js';
import { MountCache } from './mountCache.js';
import { LocalView } from './localView.js';
import { MANAGED_ID, type Availability } from '../engine/types.js';
import { describeSyncFailure } from '../engine/syncError.js';
import { downloadSlots } from './downloadSlots.js';
import type { DriveSession } from './session.js';

const mountPath = path.join(os.homedir(), 'Halyard Drive');
const work = path.join(dataDir, '.halyard', 'mount');
const changed = 'The item changed on Drive. Refresh the folder and try again.';

function checkPath(local: string): void {
    const inside = (a: string, b: string) => a === b || a.startsWith(path.join(b, '/'));
    if (inside(local, mountPath) || inside(mountPath, local) || inside(local, path.dirname(work)) || inside(path.dirname(work), local)) {
        throw new Error('The mount and its working files cannot overlap a synced folder.');
    }
}

/** Check aliases before recursive mkdir can create anything on Drive. */
export async function checkMountOverlap(local: string): Promise<void> {
    checkPath(local);
    let parent = local;
    while (true) {
        try {
            const real = await fs.realpath(parent);
            checkPath(path.resolve(real, path.relative(parent, local)));
            return;
        } catch (error) {
            if ((error as NodeJS.ErrnoException).code !== 'ENOENT' || parent === path.dirname(parent)) throw error;
            parent = path.dirname(parent);
        }
    }
}

function validName(name: string): boolean {
    return typeof name === 'string' && !!name && name !== '.' && name !== '..' &&
        !/[\/\0]/.test(name) && Buffer.byteLength(name) <= 255;
}

function describe(node: NodeEntity) {
    const folder = node.type === NodeType.Folder;
    const revision = node.activeRevision;
    if (!node.name.ok || !validName(node.name.value) || node.trashTime ||
        (!folder && (node.type !== NodeType.File || !revision?.uid || revision.claimedSize == null))) return null;
    return { uid: node.uid, parent: node.parentUid, name: node.name.value, folder,
        revision: revision?.uid ?? '', size: revision?.claimedSize ?? 0,
        mtime: (revision?.claimedModificationTime ?? node.modificationTime).getTime() };
}

type Item = NonNullable<ReturnType<typeof describe>>;
type Request = { op: string; change?: unknown; relative?: string; token: string; parent: string; name: string; uid: string;
    revision: string; stage: string; truncate: boolean; target?: string; targetRevision?: string;
    version?: string; rule?: Availability; confirmed?: boolean; sourceParent?: string; sourceName?: string };

class Mount {
    readonly token = randomUUID();
    readonly sharingToken = randomUUID();
    private readonly sharingBusy = new Set<string>();
    readonly abort = new AbortController();
    readonly items = new Map<string, Item>();
    readonly stages = new Map<string, string>();
    private readonly local?: LocalView;
    readonly cache: MountCache<Item>;
    constructor(readonly root: string, readonly work: string, readonly session: DriveSession,
        readonly bindings?: OfflineBindings, scope = '') {
        this.cache = new MountCache(session, root, scope, this.abort.signal);
        if (bindings) this.local = new LocalView(bindings.db, root, MANAGED_ID,
            uid => this.view().resolve(uid).offline, this.abort.signal);
    }

    private availabilityView?: AvailabilityView;
    private ruleRevision = -1;

    private view() {
        if (!this.bindings) throw new Error('Offline storage is unavailable.');
        const { db } = this.bindings;
        if (!this.availabilityView || this.ruleRevision !== db.availabilityRevision) {
            this.availabilityView = new AvailabilityView(db, this.root, this.items);
            this.ruleRevision = db.availabilityRevision;
            this.versions.clear();
        }
        return this.availabilityView;
    }

    private status(uid: string, view = this.view()) {
        const { linked, rule, offline, pairId, relative } = view.resolve(uid);
        const db = this.bindings!.db;
        if (!offline) return { linked, rule, availability: 'online' };
        const available = relative ? this.local?.has(uid) || db.getBaseEntry(pairId, relative)?.remoteUid === uid
            : db.getPair(pairId)?.seeded;
        return { linked, rule, availability: available ? (linked ? 'linked' : 'offline') : 'pending' };
    }

    private async availability(req: Request) {
        if (!this.bindings || !['offline', 'automatic', 'online'].includes(req.rule ?? '')) {
            throw new Error('Choose an availability setting.');
        }
        if (req.uid.startsWith('local:')) throw new Error('Wait for this item to sync first.');
        const item = this.items.get(req.uid);
        if (req.uid !== this.root && (!item || item.name !== req.name || item.parent !== req.parent ||
            item.revision !== req.revision)) throw new Error(changed);
        const { linked, pairId, excluded } = this.view().resolve(req.uid);
        if (excluded) throw new Error('This item is excluded from sync.');
        if (linked && req.rule !== 'offline' && req.confirmed !== true) {
            throw new Error('Confirm removal of local copies in the paired folder.');
        }
        const validate = () => {
            this.abort.signal.throwIfAborted();
            if (this.view().resolve(req.uid).pairId !== pairId) throw new Error(changed);
            this.local?.validateOwner(req.uid, pairId);
        };
        validate();
        await this.bindings.set(this.root, pairId, req.uid, req.rule!, validate);
        return this.status(req.uid);
    }

    private async share(req: Request) {
        if (!req.uid || req.uid === this.root || req.uid.startsWith('local:')) {
            throw new Error('Choose a synced file or folder inside Halyard Drive.');
        }
        const client = this.session.getClient();
        const item = this.items.get(req.uid);
        const validate = () => {
            this.abort.signal.throwIfAborted();
            if (client !== this.session.getClient()) throw new Error(changed);
            this.cache.assertAvailable();
            this.checkPath(req.uid);
            const current = this.items.get(req.uid);
            if (!current || current.name !== req.name || current.parent !== req.parent ||
                current.revision !== req.revision) throw new Error(changed);
        };
        validate();
        if (this.sharingBusy.has(req.uid)) throw new Error('Wait for the previous sharing request to finish.');
        this.sharingBusy.add(req.uid);
        try {
            const revision = this.local ? await this.local.sharingRevision(req) : req.revision;
            validate();
            const chain: Item[] = [];
            for (let entry = item; entry; entry = this.items.get(entry.parent ?? '')) {
                chain.unshift(entry);
                if (entry.parent === this.root) break;
            }
            if (chain[0]?.parent !== this.root || chain.map(entry => entry.name).join('/') !== req.relative) {
                throw new Error(changed);
            }
            await this.session.refreshNodes(chain.map(entry => entry.uid));
            validate();
            const hierarchy = await client.getNodeHierarchy(req.uid);
            validate();
            // Only a matching path rooted in this account's My Files is eligible.
            // An inherited editing role on someone else's share is insufficient.
            if (hierarchy.length !== chain.length + 1 || hierarchy[0].uid !== this.root ||
                hierarchy.some(node => node.trashTime) || chain.some((entry, i) => {
                    const node = describe(hierarchy[i + 1]);
                    return !node || node.uid !== entry.uid || node.parent !== entry.parent ||
                        node.name !== entry.name || node.folder !== entry.folder;
                }) || (hierarchy.at(-1)?.activeRevision?.uid ?? '') !== revision) throw new Error(changed);
            return await sharing(client, req.uid, req.change, validate);
        } finally {
            this.sharingBusy.delete(req.uid);
        }
    }

    async current(uid: string, revision?: string): Promise<Item> {
        const item = this.items.get(uid);
        if (!item) throw new Error(changed);
        await this.session.refreshNodes([uid]);
        const current = describe(await this.session.getClient().getNode(uid));
        if (!current || current.parent !== item.parent || current.name !== item.name ||
            current.revision !== item.revision || (revision !== undefined && current.revision !== revision)) {
            throw new Error(changed);
        }
        this.abort.signal.throwIfAborted();
        return current;
    }

    async source(req: Request) {
        const item = await this.current(req.uid, req.revision);
        // A fresh listing of another directory can update the same UID while
        // the kernel still has the original directory entry.
        const parent = req.op === 'rename' ? req.sourceParent : req.parent;
        const name = req.op === 'rename' ? req.sourceName : req.name;
        if (item.parent !== parent || item.name !== name) throw new Error(changed);
        return item;
    }

    async folder(uid: string): Promise<void> {
        if (uid !== this.root && !(await this.current(uid)).folder) throw new Error(changed);
    }

    async list(parent: string, previous?: string) {
        // Check for changed settings before accepting a conditional open.
        if (this.bindings) this.view();
        let version = this.cache.version;
        if (previous && this.versions.get(parent) === previous &&
            this.cache.current(previous, parent, this.items)) {
            return { version: previous, unchanged: true };
        }
        if (parent !== this.root && !this.items.get(parent)?.folder) throw new Error(changed);
        let entries: Item[] = [];
        if (!parent.startsWith('local:')) {
            const saved = await this.cache.read(parent);
            try {
                entries = await this.cache.list(parent, saved, () => this.remoteList(parent),
                    uids => this.loadNodes(parent, uids));
            } catch (error) {
                if (!describeSyncFailure(error).transient || !this.bindings) throw error;
                version = undefined;
                const cached = Array.isArray(saved) ? saved : saved?.entries;
                const { pairId } = this.view().resolve(parent);
                const db = this.bindings.db;
                const mirror = db.remoteChildren(pairId, parent);
                if (!cached && !mirror.length && !this.local?.has(parent) && !db.getPair(pairId)?.seeded) throw error;
                entries = cached ? [...cached] : [];
                const known = new Set(entries.map(item => item.uid));
                for (const row of mirror) {
                    if (known.has(row.uid) || !validName(row.name)) continue;
                    entries.push({ uid: row.uid, name: row.name, parent, folder: row.type === 'folder',
                        revision: row.revision_uid ?? '', size: row.size, mtime: row.mtime });
                }
            }
        }
        const view = this.bindings ? this.view() : undefined;
        if (this.local && view) {
            for (const item of entries) this.remember(item);
            entries = await this.local.merge(parent, entries, uid => view.resolve(uid).offline);
        }
        for (const item of entries) this.remember(item);
        // Only a manager with file watchers can vouch for the local overlay.
        if (this.local?.has(parent) && !this.bindings?.watched) version = undefined;
        if (version) this.versions.set(parent, version);
        else this.versions.delete(parent);
        if (!view || !this.bindings) return { entries, version };
        // Share a single SQLite read snapshot for all offline checks. Never
        // hold the transaction across filesystem or SDK requests.
        return this.bindings.db.transaction(() => ({
            version, entries: entries.map(item => ({ ...item, ...this.status(item.uid, view) })),
        }));
    }

    private async remoteList(parent: string) {
        await this.folder(parent);
        const client = this.session.getClient();
        const uids = [];
        for await (const uid of client.iterateFolderChildrenNodeUids(parent, undefined, this.abort.signal)) uids.push(uid);
        return this.loadNodes(parent, uids);
    }

    private async loadNodes(parent: string, uids: string[]) {
        const client = this.session.getClient();
        const entries: Item[] = [];
        if (uids.length) {
            await this.session.refreshNodes(uids);
            for await (const node of client.iterateNodes(uids, this.abort.signal)) {
                if ('missingUid' in node) throw new Error(changed);
                const item = describe(node);
                if (!item || item.parent !== parent) continue;
                entries.push(item);
            }
        }
        return entries;
    }

    async stage(req: Request) {
        const stage = randomUUID();
        const file = path.join(this.work, stage);
        const handle = await fs.open(file, 'wx', 0o600);
        try {
            const local = await this.local?.stage(req, file);
            const item = !local && req.uid ? await this.source(req) : null;
            if (item?.folder) throw new Error(changed);
            if (item && req.truncate !== true) {
                const signal = this.abort.signal;
                await downloadSlots.run(async () => {
                    const client = this.session.getClient();
                    const output = handle.createWriteStream();
                    output.on('error', () => {});
                    try {
                        const downloader = await client.getFileRevisionDownloader(item.revision, signal);
                        const transfer = downloader.downloadToStream(Writable.toWeb(output) as WritableStream);
                        await transfer.completion();
                        if (transfer.isDownloadCompleteWithSignatureIssues()) throw new Error('File verification failed.');
                        if (!output.writableEnded) output.end();
                        await finished(output);
                    } finally { output.destroy(); }
                }, signal);
                if ((await fs.stat(file)).size !== item.size) throw new Error('Incomplete download.');
            }
            this.abort.signal.throwIfAborted();
            this.stages.set(stage, req.uid);
            return { stage, file };
        } catch (error) {
            await fs.rm(file, { force: true });
            throw error;
        } finally { await handle.close(); }
    }

    async save(req: Request) {
        if (!this.stages.has(req.stage) || this.stages.get(req.stage) !== req.uid) throw new Error(changed);
        const local = await this.local?.save(req, path.join(this.work, req.stage));
        if (local) {
            this.items.set(local.uid, local);
            this.stages.set(req.stage, local.uid);
            return local;
        }
        if (req.uid) {
            if ((await this.source(req)).folder) throw new Error(changed);
        } else {
            await this.folder(req.parent);
        }
        const handle = await fs.open(path.join(this.work, req.stage), constants.O_RDONLY | constants.O_NOFOLLOW);
        try {
            const stats = await handle.stat();
            if (!stats.isFile() || stats.nlink !== 1) throw new Error('Invalid working file.');
            const metadata = { mediaType: mediaTypeFor(req.name), expectedSize: stats.size, modificationTime: stats.mtime };
            const client = this.session.getClient();
            const signal = this.abort.signal;
            signal.throwIfAborted();
            const uploader = req.uid
                ? await client.getFileRevisionUploader(req.uid, metadata, signal)
                : await client.getFileUploader(req.parent, req.name, metadata, signal);
            const stream = Readable.toWeb(handle.createReadStream()) as unknown as ReadableStream;
            const transfer = await uploader.uploadFromStream(stream, [], () => {});
            const result = await transfer.completion();
            const item = { uid: result.nodeUid, parent: req.parent, name: req.name, folder: false,
                revision: result.nodeRevisionUid, size: stats.size, mtime: stats.mtimeMs };
            this.items.set(item.uid, item);
            this.stages.set(req.stage, item.uid);
            return item;
        } finally { await handle.close(); }
    }

    async trash(item: Item) {
        const client = this.session.getClient();
        if (item.folder) {
            for await (const _ of client.iterateFolderChildrenNodeUids(item.uid, undefined, this.abort.signal)) {
                throw new Error('The folder is not empty.');
            }
        }
        for await (const result of client.trashNodes([item.uid], this.abort.signal)) {
            if (!result.ok) throw result.error;
            // The SDK treats a missing per-item response as success.
            await this.session.refreshNodes([item.uid]);
            if (result.uid !== item.uid || !(await client.getNode(item.uid)).trashTime) {
                throw new Error('Could not confirm the deletion. Check Drive Trash.');
            }
            this.items.delete(item.uid);
            return;
        }
        throw new Error(changed);
    }

    async rename(req: Request) {
        const client = this.session.getClient();
        await this.folder(req.parent);
        const item = await this.source(req);
        // Editors commonly save by renaming a temporary file over the original.
        // Keep the original in Drive until its replacement is in place.
        const target = req.target ? await this.current(req.target, req.targetRevision) : null;
        if (target && (target.folder || item.folder || target.parent !== req.parent ||
            target.name !== req.name || target.uid === item.uid)) throw new Error(changed);
        const backup = '.halyard-save-' + randomUUID();
        if (target) await client.renameNode(target.uid, backup);
        let moved = false;
        try {
            if (item.parent !== req.parent) {
                for await (const result of client.moveNodes([item.uid], req.parent, this.abort.signal)) {
                    if (!result.ok) throw result.error;
                    moved = true;
                }
                if (!moved) throw new Error(changed);
            }
            if (item.name !== req.name) await client.renameNode(item.uid, req.name);
        } catch (error) {
            if (moved && item.parent) {
                for await (const result of client.moveNodes([item.uid], item.parent)) {
                    if (!result.ok) throw result.error;
                }
            }
            if (target) await client.renameNode(target.uid, target.name);
            throw error;
        }
        Object.assign(item, { name: req.name, parent: req.parent });
        this.items.set(item.uid, item);
        if (target) {
            target.name = backup;
            this.items.set(target.uid, target);
            try {
                await this.trash(await this.current(target.uid));
            } catch {
                // The replacement already committed. Returning an error would
                // invite an editor to retry a move whose source no longer exists.
                return { ...item, warning: `File saved. Check the backup ${backup} in this folder or Drive Trash.` };
            }
        }
        return item;
    }

    private readonly versions = new Map<string, string>();

    localChanged() {
        this.versions.clear();
    }

    private remember(item: Item) {
        const old = this.items.get(item.uid);
        if (old?.parent && old.parent !== item.parent) this.versions.delete(old.parent);
        this.items.set(item.uid, item);
    }

    private checkPath(uid: string | undefined) {
        const seen = new Set<string>();
        while (uid && uid !== this.root) {
            if (seen.has(uid) || this.cache.removed(uid)) throw new Error(changed);
            seen.add(uid);
            uid = this.items.get(uid)?.parent;
        }
    }

    async run(req: Request) {
        this.cache.assertAvailable();
        this.checkPath(req.parent);
        this.checkPath(req.sourceParent);
        this.checkPath(req.uid);
        let local = this.local?.has(req.uid);
        try {
            const result = await this.execute(req);
            if ('uid' in result && typeof result.uid === 'string') local = this.local?.has(result.uid);
            return result;
        } finally {
            // Also invalidate after an ambiguous write failure. Drive may have
            // committed the change before the response was lost.
            if (req.op === 'availability') this.versions.clear();
            if (['save', 'mkdir', 'trash', 'rename'].includes(req.op)) {
                for (const parent of new Set([req.parent, req.sourceParent])) {
                    if (!parent) continue;
                    this.versions.delete(parent);
                    if (!local && !this.cache.revoked) await this.cache.invalidate(parent);
                }
            }
        }
    }

    private async execute(req: Request) {
        if (['mkdir', 'save', 'rename'].includes(req.op) && !validName(req.name)) throw new Error('Invalid filename.');
        switch (req.op) {
            case 'sharing': return this.share(req);
            case 'status': return this.status(req.uid);
            case 'availability': return this.availability(req);
            case 'list': return this.list(req.parent, req.version);
            case 'stage': return this.stage(req);
            case 'release':
                this.stages.delete(req.stage);
                return {};
            case 'save': return this.save(req);
            case 'mkdir': {
                const local = await this.local?.mkdir(req);
                if (local) {
                    this.items.set(local.uid, local);
                    return local;
                }
                await this.folder(req.parent);
                const item = describe(await this.session.getClient().createFolder(req.parent, req.name));
                if (!item) throw new Error(changed);
                this.items.set(item.uid, item);
                return item;
            }
            case 'trash':
                if (await this.local?.trash(req)) this.items.delete(req.uid);
                else await this.trash(await this.source(req));
                return {};
            case 'rename': {
                const local = await this.local?.rename(req);
                if (!local) return this.rename(req);
                this.items.set(local.uid, local);
                return local;
            }
            default: throw new Error('Unknown mount operation.');
        }
    }
}

export class DriveMount {
    private active?: Mount;
    private generation = 0;
    private pending = new Set<Promise<unknown>>();
    constructor(private readonly session: DriveSession, private readonly bindings?: OfflineBindings,
        private readonly watch?: (scope: string, enable: boolean) => void) {}

    get scope() { return this.active?.cache.scope; }

    localChanged() { this.active?.localChanged(); }

    async events(scope: string) {
        const mount = this.active;
        if (!mount || mount.cache.scope !== scope) return;
        const update = mount.cache.update();
        this.pending.add(update);
        try {
            await update;
            if (mount.cache.revoked && mount === this.active) {
                this.watch?.(scope, false);
                mount.abort.abort();
            }
        } finally { this.pending.delete(update); }
    }

    async stop(): Promise<void> {
        this.generation++;
        if (this.scope) this.watch?.(this.scope, false);
        this.active?.abort.abort();
        this.active = undefined;
        // createFolder and renameNode cannot be cancelled. Let them settle
        // before the SDK signs out or another mount starts.
        await Promise.allSettled(this.pending);
    }

    async request(req: Request, pairs: () => string[]) {
        if (!req || typeof req.op !== 'string') throw new Error('Invalid mount request.');
        if (req.op === 'start') {
            const stopping = this.stop();
            const generation = this.generation;
            await stopping;
            const client = this.session.getClient();
            for (const local of pairs()) await checkMountOverlap(local);
            let root: string;
            let scope = '';
            try {
                const folder = await client.getMyFilesRootFolder();
                root = folder.uid;
                scope = folder.treeEventScopeId;
                await this.session.mountMetadata?.('root', root).catch(() => {});
            } catch (error) {
                if (!describeSyncFailure(error).transient) throw error;
                const cached = await this.session.mountMetadata?.<string>('root');
                if (!cached) throw error;
                root = cached;
            }
            const managed = this.bindings?.db.getPair(MANAGED_ID);
            if (managed && managed.remoteUid !== root) throw new Error('Sign in to the account that owns the offline files.');
            await fs.mkdir(work, { mode: 0o700, recursive: true });
            if (await fs.realpath(work) !== work) throw new Error('Check the mount working folder for symbolic links.');
            if (generation !== this.generation || client !== this.session.getClient()) throw new Error(changed);
            const mount = new Mount(root, work, this.session, this.bindings, scope);
            this.active = mount;
            const init = mount.cache.init();
            this.pending.add(init);
            let resume;
            try { resume = await init; } finally { this.pending.delete(init); }
            mount.abort.signal.throwIfAborted();
            if (mount.cache.scope) {
                this.watch?.(mount.cache.scope, true);
                if (resume) void this.events(mount.cache.scope);
            }
            return { token: mount.token, sharingToken: mount.sharingToken, root, path: mountPath };
        }
        const mount = this.active;
        if (!mount || req.token !== (req.op === 'sharing' ? mount.sharingToken : mount.token)) {
            throw new Error('Mount expired. Mount Halyard Drive again.');
        }
        if (req.op === 'stop') {
            await this.stop();
            return {};
        }
        this.session.getClient();
        if (['sharing', 'stage', 'save', 'trash', 'rename'].includes(req.op) &&
            (typeof req.uid !== 'string' || typeof req.revision !== 'string' ||
                (req.target && typeof req.targetRevision !== 'string'))) throw new Error('Invalid mount request.');
        const operation = mount.run(req);
        this.pending.add(operation);
        try {
            const result = await operation;
            mount.abort.signal.throwIfAborted();
            return result;
        } finally {
            this.pending.delete(operation);
        }
    }
}
