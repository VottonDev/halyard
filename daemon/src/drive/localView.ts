import { createHash, randomUUID } from 'node:crypto';
import { constants, type BigIntStats } from 'node:fs';
import fs, { type FileHandle } from 'node:fs/promises';
import path from 'node:path';

import { PARTIAL_DOWNLOAD_SUFFIX } from '../config.js';
import type { SyncDatabase } from '../engine/db.js';
import { compileExcludes } from '../engine/exclude.js';
import { isIgnoredName } from '../engine/localScan.js';
import { MANAGED_ID, type Pair } from '../engine/types.js';

type Item = {
    uid: string;
    parent: string | undefined;
    name: string;
    folder: boolean;
    revision: string;
    size: number;
    mtime: number;
};
type Request = Pick<Item, 'uid' | 'revision' | 'name'> & {
    parent: string;
    sourceParent?: string;
    sourceName?: string;
    target?: string;
    targetRevision?: string;
    truncate?: boolean;
};
type Ref = { pair: Pair; relative: string; item: Item; identity: string };

const changed = 'The local item changed. Refresh the folder and try again.';
const protectedFolder = 'Manage this folder in Halyard instead.';
const directoryFlags = constants.O_DIRECTORY | constants.O_NOFOLLOW | constants.O_RDONLY;
const fileFlags = constants.O_NOFOLLOW | constants.O_NONBLOCK;

function identity(stats: BigIntStats): string {
    return `${stats.dev}:${stats.ino}`;
}

function revision(stats: BigIntStats): string {
    return `local:${identity(stats)}:${stats.size}:${stats.mtimeNs}:${stats.ctimeNs}`;
}

function allowed(name: string): boolean {
    return !!name && name !== '.' && name !== '..' && !/[\/\0]/.test(name) &&
        Buffer.byteLength(name) <= 255 && !isIgnoredName(name);
}

function child(directory: FileHandle, name: string): string {
    return `/proc/self/fd/${directory.fd}/${name}`;
}

/** The pair watcher and reconciler own all transfers for local files. */
export class LocalView {
    private readonly refs = new Map<string, Ref>();
    private readonly remoteNames = new Map<string, Set<string>>();
    private readonly folders = new Map<string, Item>();
    private readonly owners = new Map<string, Pair | undefined>();
    // GTK writes a temporary file, then renames it over the edited document.
    // Only this mount's own scratch files are addressable while ignored by sync.
    private readonly scratch = new Map<string, Item>();
    private readonly localFileParents = new Set<string>();

    constructor(
        private readonly db: SyncDatabase,
        private readonly rootUid: string,
        private readonly managedPairId = MANAGED_ID,
        private readonly offline: (uid: string) => boolean = () => false,
        private readonly signal?: AbortSignal,
    ) {}

    has(uid: string): boolean {
        return this.refs.has(uid);
    }

    /** A confirmation for one computer folder must never apply to a new one. */
    validateOwner(uid: string, pairId: string): void {
        const owner = this.refs.get(uid)?.pair ?? this.owners.get(uid);
        if (!owner && !this.owners.has(uid)) return;
        if ((owner?.id ?? this.managedPairId) !== pairId) throw new Error(changed);
        if (!owner) return;
        const pair = this.db.getPair(pairId);
        if (!pair?.enabled || pair.remoteUid !== owner.remoteUid || pair.localPath !== owner.localPath ||
            JSON.stringify(pair.excludes) !== JSON.stringify(owner.excludes)) throw new Error(changed);
    }

    private check(ref: Ref): void {
        this.signal?.throwIfAborted();
        const pair = this.db.getPair(ref.pair.id);
        if (!pair?.enabled || !pair.seeded || pair.remoteUid !== ref.pair.remoteUid ||
            pair.localPath !== ref.pair.localPath || compileExcludes(pair.excludes)(ref.relative)) {
            throw new Error(changed);
        }
    }

    // Open each component relative to a pinned directory descriptor. Replacing
    // a parent with a symlink during a copy must never redirect the final write.
    private async directory<T>(ref: Ref, fn: (dir: FileHandle) => Promise<T>): Promise<T> {
        this.check(ref);
        if (!ref.item.folder) throw new Error(changed);
        let dir = await fs.open(ref.pair.localPath, directoryFlags);
        try {
            if (await fs.realpath(`/proc/self/fd/${dir.fd}`) !== ref.pair.localPath) throw new Error(changed);
            for (const part of ref.relative ? ref.relative.split('/') : []) {
                if (!allowed(part)) throw new Error(changed);
                const next = await fs.open(child(dir, part), directoryFlags);
                await dir.close();
                dir = next;
            }
            if (identity(await dir.stat({ bigint: true })) !== ref.identity) throw new Error(changed);
            this.check(ref);
            return await fn(dir);
        } finally {
            await dir.close();
        }
    }

    private async bindRoot(pair: Pair, item: Item): Promise<void> {
        if (pair.id === this.managedPairId && item.uid !== this.rootUid) return;
        const stats = await fs.lstat(pair.localPath, { bigint: true }).catch(error => {
            // A missing pair must never hide unrelated entries or be recreated.
            if (error.code === 'ENOENT' || error.code === 'EACCES') return null;
            throw error;
        });
        if (!stats?.isDirectory()) return;
        this.refs.set(item.uid, { pair, item, relative: '', identity: identity(stats) });
    }

    private remember(parent: Ref, name: string, stats: BigIntStats, uid?: string): Item {
        const relative = path.join(parent.relative, name);
        const folder = stats.isDirectory();
        const item = {
            uid: uid ?? `local:${parent.pair.id}:${identity(stats)}`,
            parent: parent.item.uid, name, folder,
            revision: folder ? '' : revision(stats),
            size: folder ? 0 : Number(stats.size), mtime: Number(stats.mtimeMs),
        };
        this.refs.set(item.uid, { pair: parent.pair, relative, item, identity: identity(stats) });
        return item;
    }

    /** A pin can finish downloading while its containing folder stays open. */
    private async findParent(uid: string, roots: Map<string, Pair>): Promise<Ref | undefined> {
        const chain: Item[] = [];
        const seen = new Set<string>();
        while (!this.refs.has(uid) && !roots.has(uid)) {
            const item = this.folders.get(uid);
            if (!item?.parent || !allowed(item.name) || seen.has(uid)) return;
            seen.add(uid);
            chain.unshift(item);
            uid = item.parent;
        }
        const root = roots.get(uid);
        if (root && this.refs.get(uid)?.pair.id !== root.id) {
            const item = this.folders.get(uid);
            if (item) await this.bindRoot(root, item);
        }
        for (const item of chain) {
            const parent = this.refs.get(uid);
            if (!parent) return;
            const relative = path.join(parent.relative, item.name);
            const base = this.db.getBaseEntry(parent.pair.id, relative);
            if (base?.remoteUid !== item.uid || base.type !== 'folder' || compileExcludes(parent.pair.excludes)(relative)) return;
            const stats = await this.directory(parent, dir => fs.lstat(child(dir, item.name), { bigint: true }));
            if (!stats.isDirectory()) return;
            this.remember(parent, item.name, stats, item.uid);
            uid = item.uid;
        }
        return this.refs.get(uid);
    }

    /** Overlay only immediate children. A linked folder takes precedence over managed storage. */
    async merge(parentUid: string, entries: Item[], offline = this.offline): Promise<Item[]> {
        const roots = new Map<string, Pair>();
        const pairs = this.db.listPairs();
        const linked = new Map(pairs.filter(pair => pair.id !== this.managedPairId).map(pair => [pair.remoteUid, pair]));
        for (const pair of pairs) {
            if (pair.enabled && pair.seeded && (pair.id !== this.managedPairId || !roots.has(pair.remoteUid))) {
                roots.set(pair.remoteUid, pair);
            }
        }
        if (parentUid === this.rootUid) {
            this.owners.set(parentUid, linked.get(parentUid));
            this.refs.delete(parentUid);
            this.folders.set(parentUid, { uid: parentUid, name: '', parent: undefined, folder: true,
                revision: '', size: 0, mtime: 0 });
        }
        for (const item of entries) {
            this.owners.set(item.uid, linked.get(item.uid) ?? this.owners.get(parentUid));
            // Clear old bindings on eviction. A stale local revision still fails in source().
            this.refs.delete(item.uid);
            const pair = roots.get(item.uid);
            if (item.folder) this.folders.set(item.uid, item);
            if (item.folder && pair) await this.bindRoot(pair, item);
        }
        const parent = await this.findParent(parentUid, roots);
        if (!parent) return entries;
        this.remoteNames.set(parentUid, new Set(entries.map(item => item.name)));
        const excluded = compileExcludes(parent.pair.excludes);
        const result = new Map(entries.map(item => [item.name, item]));
        return this.directory(parent, async dir => {
            const names = new Set(await fs.readdir(`/proc/self/fd/${dir.fd}`));
            for (const remote of entries) {
                if (names.has(remote.name) || !allowed(remote.name) || roots.has(remote.uid)) continue;
                const relative = path.join(parent.relative, remote.name);
                // Do not resurrect a pending local deletion from a stale Drive listing.
                if (!excluded(relative) && this.db.getBaseEntry(parent.pair.id, relative)?.remoteUid === remote.uid &&
                    offline(remote.uid)) result.delete(remote.name);
            }
            for (const name of names) {
                const relative = path.join(parent.relative, name);
                const remote = result.get(name);
                if (!allowed(name) || excluded(relative) || (remote && roots.has(remote.uid))) continue;
                const stats = await fs.lstat(child(dir, name), { bigint: true }).catch(error => {
                    if (error.code === 'ENOENT') return null;
                    throw error;
                });
                if (!stats || !(stats.isDirectory() || (stats.isFile() && stats.nlink === 1n))) continue;
                const base = this.db.getBaseEntry(parent.pair.id, relative);
                const uid = base?.type === (stats.isDirectory() ? 'folder' : 'file') ? base.remoteUid : undefined;
                if (uid && roots.has(uid)) continue;
                result.set(name, this.remember(parent, name, stats, uid));
            }
            this.localFileParents.delete(parentUid);
            if ([...result.values()].some(item => !item.folder && this.refs.has(item.uid))) {
                this.localFileParents.add(parentUid);
            }
            for (const item of this.scratch.values()) {
                if (item.parent === parentUid && names.has(item.name) && !result.has(item.name)) {
                    result.set(item.name, item);
                }
            }
            this.check(parent);
            return [...result.values()];
        });
    }

    private source(uid: string, parent?: string, name?: string, version?: string): Ref | undefined {
        const ref = this.refs.get(uid);
        if (!ref) {
            if (uid.startsWith('local:') || version?.startsWith('local:')) throw new Error(changed);
            if (uid && this.db.listPairs().some(pair => pair.remoteUid === uid)) throw new Error(protectedFolder);
            return undefined;
        }
        if (!ref.relative) throw new Error(protectedFolder);
        if (ref.item.parent !== parent || ref.item.name !== name || ref.item.revision !== version) {
            throw new Error(changed);
        }
        this.check(ref);
        return ref;
    }

    private parent(ref: Ref): Ref {
        const dir = this.refs.get(ref.item.parent!);
        if (!dir || dir.pair.id !== ref.pair.id || path.join(dir.relative, ref.item.name) !== ref.relative) {
            throw new Error(changed);
        }
        return dir;
    }

    private destination(uid: string, name: string, op: 'create' | 'mkdir' | 'move' | 'replace'): Ref | undefined {
        const parent = this.refs.get(uid);
        const moving = op === 'move' || op === 'replace';
        const scratch = op === 'create' && /^\.goutputstream-[A-Za-z0-9_-]{1,128}$/.test(name);
        const editingPin = scratch && this.localFileParents.has(uid);
        if (!parent || (!moving && !editingPin && !uid.startsWith('local:') && !this.offline(uid))) return undefined;
        this.check(parent);
        if (op !== 'replace' && this.remoteNames.get(uid)?.has(name)) throw new Error(changed);
        if ((!allowed(name) && !scratch) || compileExcludes(parent.pair.excludes)(path.join(parent.relative, name))) {
            throw new Error('This name is excluded from folder sync.');
        }
        return parent;
    }

    private async current(ref: Ref, file: string): Promise<BigIntStats> {
        const stats = await fs.lstat(file, { bigint: true });
        if (ref.item.folder ? !stats.isDirectory() || identity(stats) !== ref.identity :
            !stats.isFile() || stats.nlink !== 1n || revision(stats) !== ref.item.revision) {
            throw new Error(changed);
        }
        this.check(ref);
        return stats;
    }

    /** A local overlay has an inode revision, not the revision that would be shared. */
    async sharingRevision(req: Request): Promise<string> {
        const ref = this.refs.get(req.uid);
        if (!ref?.relative) return req.revision;
        this.source(req.uid, req.parent, req.name, req.revision);
        return this.directory(this.parent(ref), async dir => {
            const stats = await this.current(ref, child(dir, req.name));
            const base = this.db.getBaseEntry(ref.pair.id, ref.relative);
            if (!base || base.remoteUid !== req.uid ||
                (base.localInode !== null && base.localInode !== Number(stats.ino)) ||
                (base.localDevice !== null && base.localDevice !== Number(stats.dev)) ||
                (!ref.item.folder && (base.localMtime !== Number(stats.mtimeMs) ||
                    base.localSize !== Number(stats.size) || !base.remoteRevisionUid))) {
                throw new Error('Wait for this item to sync before sharing it.');
            }
            return base.remoteRevisionUid ?? '';
        });
    }

    private async copy(from: string, to: string, create: boolean, mode = 0o600): Promise<void> {
        const input = await fs.open(from, fileFlags | constants.O_RDONLY);
        try {
            const src = await input.stat();
            if (!src.isFile() || src.nlink !== 1) throw new Error(changed);
            const flags = fileFlags | constants.O_WRONLY | (create ? constants.O_CREAT | constants.O_EXCL : 0);
            const output = await fs.open(to, flags, 0o600);
            try {
                const dest = await output.stat();
                if (!dest.isFile() || dest.nlink !== 1 || dest.size !== 0) throw new Error(changed);
                await output.writeFile(input.createReadStream(), { signal: this.signal });
                if ((await output.stat()).size !== src.size) throw new Error(changed);
                if (create) {
                    await output.chmod(mode);
                    await output.sync();
                }
            } finally { await output.close(); }
        } finally { await input.close(); }
    }

    async stage(req: Request, file: string): Promise<boolean> {
        const ref = this.source(req.uid, req.parent, req.name, req.revision);
        if (!ref) return false;
        if (ref.item.folder) throw new Error(changed);
        return this.directory(this.parent(ref), async dir => {
            const source = child(dir, ref.item.name);
            await this.current(ref, source);
            if (!req.truncate) {
                await this.copy(source, file, false);
                await this.current(ref, source);
            }
            return true;
        });
    }

    async save(req: Request, file: string): Promise<Item | null> {
        const ref = this.source(req.uid, req.parent, req.name, req.revision);
        if (ref?.item.folder) throw new Error(changed);
        const parent = ref ? this.parent(ref) : !req.uid && this.destination(req.parent, req.name, 'create');
        if (!parent) return null;
        return this.directory(parent, async dir => {
            const target = child(dir, req.name);
            const tmp = child(dir, randomUUID() + PARTIAL_DOWNLOAD_SUFFIX);
            try {
                const mode = ref ? Number((await this.current(ref, target)).mode & 0o777n) : 0o600;
                await this.copy(file, tmp, true, mode);
                this.check(parent);
                if (ref) {
                    await this.current(ref, target);
                    await fs.rename(tmp, target);
                } else {
                    // link(2) cannot overwrite a concurrent local creation.
                    await fs.link(tmp, target);
                    await fs.unlink(tmp);
                }
                const item = this.remember(parent, req.name, await fs.lstat(target, { bigint: true }), ref?.item.uid);
                if (isIgnoredName(item.name)) this.scratch.set(item.uid, item);
                return item;
            } finally { await fs.rm(tmp, { force: true }); }
        });
    }

    async mkdir(req: Pick<Request, 'parent' | 'name'>): Promise<Item | null> {
        const parent = this.destination(req.parent, req.name, 'mkdir');
        if (!parent) return null;
        return this.directory(parent, async dir => {
            const target = child(dir, req.name);
            await fs.mkdir(target, { mode: 0o700 });
            return this.remember(parent, req.name, await fs.lstat(target, { bigint: true }));
        });
    }

    /** Only replace or delete a file if its bytes are already recoverable on Drive. */
    private async safeToRemove(ref: Ref, file: string): Promise<void> {
        await this.current(ref, file);
        if (ref.item.folder || this.scratch.has(ref.item.uid)) return;
        const input = await fs.open(file, fileFlags | constants.O_RDONLY);
        const hash = createHash('sha1');
        try {
            for await (const bytes of input.createReadStream()) {
                this.signal?.throwIfAborted();
                hash.update(bytes);
            }
        } finally { await input.close(); }
        const base = this.db.getBaseEntry(ref.pair.id, ref.relative);
        if (!base || base.remoteUid !== ref.item.uid || base.localHash?.toLowerCase() !== hash.digest('hex')) {
            throw new Error('Wait for the local file to sync before you replace or delete it.');
        }
        await this.current(ref, file);
    }

    // The sync engine pauses on an empty root with durable state, because
    // it cannot distinguish an empty folder from a missing filesystem.
    private async guardLastChild(parent: Ref, ref: Ref, dir: FileHandle): Promise<void> {
        if (parent.relative || !this.db.getBaseEntry(ref.pair.id, ref.relative)) return;
        const excluded = compileExcludes(parent.pair.excludes);
        const siblings = await fs.readdir(`/proc/self/fd/${dir.fd}`, { withFileTypes: true });
        if (!siblings.some(entry => entry.name !== ref.item.name && allowed(entry.name) && !excluded(entry.name) &&
            (entry.isDirectory() || entry.isFile()))) {
            throw new Error('Keep at least one synced item in this folder. Delete the last item on Drive instead.');
        }
    }

    async trash(req: Request): Promise<boolean> {
        const ref = this.source(req.uid, req.parent, req.name, req.revision);
        if (!ref) return false;
        const parent = this.parent(ref);
        return this.directory(parent, async dir => {
            const file = child(dir, req.name);
            await this.safeToRemove(ref, file);
            await this.guardLastChild(parent, ref, dir);
            await this.current(ref, file);
            if (ref.item.folder) await fs.rmdir(file);
            else await fs.unlink(file);
            this.refs.delete(req.uid);
            this.scratch.delete(req.uid);
            return true;
        });
    }

    async rename(req: Request): Promise<Item | null> {
        const ref = this.source(req.uid, req.sourceParent, req.sourceName, req.revision);
        const target = req.target ? this.source(req.target, req.parent, req.name, req.targetRevision) : undefined;
        if (!ref && !target) return null;
        const dest = this.destination(req.parent, req.name, req.target ? 'replace' : 'move');
        // An SDK move and a local rename cannot commit atomically. In particular
        // never delete a local scratch file before a remote save succeeds.
        if (!ref || !dest || ref.pair.id !== dest.pair.id || (req.target && !target)) {
            if (this.scratch.has(req.uid)) {
                throw new Error('Keep the destination file offline before you save this edit. The temporary file is still in this folder.');
            }
            throw new Error('Copy the item between these folders, then delete the original after it syncs.');
        }
        if (target && (target.item.folder || ref.item.folder || target === ref)) throw new Error(changed);
        return this.directory(this.parent(ref), async from => this.directory(dest, async to => {
            const source = child(from, ref.item.name);
            const file = child(to, req.name);
            if (target) await this.safeToRemove(target, file);
            else if (await fs.lstat(file).catch(error => {
                if (error.code === 'ENOENT') return null;
                throw error;
            })) throw new Error(changed);
            await this.current(ref, source);
            await fs.rename(source, file);
            if (target) this.refs.delete(target.item.uid);
            this.scratch.delete(ref.item.uid);
            return this.remember(dest, req.name, await fs.lstat(file, { bigint: true }), ref.item.uid);
        }));
    }
}
