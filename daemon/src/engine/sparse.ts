import { constants, lstatSync, rmdirSync, unlinkSync } from 'node:fs';
import fs from 'node:fs/promises';
import path from 'node:path';

import type { SyncDatabase } from './db.js';
import { hashFile, isIgnoredName } from './localScan.js';
import type { BaseEntry, LocalItem, Pair, RemoteItem } from './types.js';

type Snapshot = {
    local: Map<string, LocalItem>;
    base: Map<string, BaseEntry>;
    remote: Map<string, RemoteItem>;
};

type Rule = 'online' | 'offline';
type Policy = Rule | 'linked' | 'ignored';

function parent(relative: string): string {
    const slash = relative.lastIndexOf('/');
    return slash < 0 ? '' : relative.slice(0, slash);
}

function includeParents(paths: Set<string>, relative: string): void {
    for (let dir = parent(relative); dir && !paths.has(dir); dir = parent(dir)) paths.add(dir);
}

/**
 * Inherit from the current parent. A rule follows a node across renames.
 * Structural directories for a pinned descendant do not pin their siblings.
 * A linked folder owns its whole subtree, even when its sync is paused.
 */
export function sparseSelection(
    rootUid: string,
    remote: Map<string, RemoteItem>,
    rules: Map<string, Rule>,
    linked: Set<string>,
    fallback: Rule = 'online',
): { selected: Set<string>; ownership: Map<string, Policy> } {
    const ownership = new Map<string, Policy>([['', linked.has(rootUid) ? 'linked' : rules.get(rootUid) ?? fallback]]);
    const selected = new Set<string>();
    function resolve(relative: string): Policy {
        const known = ownership.get(relative);
        if (known) return known;
        const item = remote.get(relative);
        if (!item) throw new Error('The Drive folder list is incomplete. Try syncing again.');
        const inherited = resolve(parent(relative));
        const name = path.basename(relative);
        const policy = inherited === 'ignored' || isIgnoredName(name) ? 'ignored'
            : inherited === 'linked' || linked.has(item.uid) ? 'linked'
            : rules.get(item.uid) ?? inherited;
        ownership.set(relative, policy);
        return policy;
    }
    for (const relative of remote.keys()) {
        if (resolve(relative) === 'offline') {
            selected.add(relative);
            includeParents(selected, relative);
        }
    }
    return { selected, ownership };
}

/**
 * Release a local copy only if its bytes still match the agreed revision.
 * Forget that one agreement before unlinking. After a crash a surviving file
 * is compared with Drive again. A missing copy can never become a deletion.
 */
async function releaseCopy(
    db: SyncDatabase, pair: Pair, local: LocalItem, base: BaseEntry, remote: RemoteItem,
    signal?: AbortSignal,
): Promise<boolean> {
    if (base.remoteUid !== remote.uid || base.type !== local.type || base.type !== remote.type ||
        base.remoteRevisionUid !== remote.revisionUid) return false;
    const absolute = path.resolve(pair.localPath, local.path);
    if (!absolute.startsWith(path.resolve(pair.localPath) + path.sep)) throw new Error('Invalid offline path.');
    const directory = await fs.open(path.dirname(absolute), constants.O_DIRECTORY | constants.O_NOFOLLOW);
    try {
        // Pin the parent while hashing. A concurrent symlink replacement must
        // not redirect the unlink to a different folder.
        const root = `/proc/self/fd/${directory.fd}`;
        if ((await fs.realpath(root)) !== path.dirname(absolute)) throw new Error('The local folder changed.');
        const file = path.join(root, path.basename(absolute));
        const before = await fs.lstat(file);
        if (before.dev !== local.device || before.ino !== local.inode) return false;
        if (local.type === 'folder') {
            if (!before.isDirectory() || (await fs.readdir(file)).length > 0) return false;
        } else {
            if (!before.isFile() || before.nlink !== 1 || !base.localHash || !base.remoteRevisionUid ||
                local.size !== base.localSize || before.size !== local.size ||
                Math.floor(before.mtimeMs) !== local.mtime) return false;
            local.hash = await hashFile(file, signal);
            if (!local.hash || local.hash !== base.localHash.toLowerCase()) return false;
        }
        signal?.throwIfAborted();
        db.deleteBaseRow(pair.id, local.path);
        // Check again after the SQLite write. Do not yield to the event loop
        // between the final identity check and removal.
        const after = lstatSync(file, { throwIfNoEntry: false });
        if (after) {
            if (before.dev !== after.dev || before.ino !== after.ino || before.ctimeMs !== after.ctimeMs ||
                before.size !== after.size || before.mtimeMs !== after.mtimeMs) {
                db.setBaseEntry(pair.id, base);
                throw new Error(`${local.path} changed while Halyard checked it. Sync again to keep your changes.`);
            }
            if (local.type === 'folder') rmdirSync(file);
            else unlinkSync(file);
        }
        return true;
    } finally {
        await directory.close();
    }
}

/**
 * Project the complete event mirror into the three views the reconciler sees.
 * Unknown or changed local content stays in the merge until it syncs. A remote
 * move must also remain visible until the reconciler has moved the local copy.
 */
export async function applyAvailability(
    pair: Pair, db: SyncDatabase, { local, remote, base }: Snapshot, signal?: AbortSignal,
): Promise<boolean> {
    const rules = db.availabilityRules(pair.managed ? undefined : pair.id);
    if (!pair.managed && !rules.size) return false;
    const linked = new Set(pair.managed ? db.listPairs().filter(p => !p.managed).map(p => p.remoteUid) : []);
    const { selected, ownership } = sparseSelection(pair.remoteUid, remote, rules, linked,
        pair.managed ? 'online' : 'offline');
    const oldByUid = new Map(Array.from(base.values(), entry => [entry.remoteUid, entry]));
    const protectedPaths = new Set<string>();
    for (const conflict of db.listConflicts(pair.id)) {
        protectedPaths.add(conflict.path);
        if (conflict.keptCopyPath) protectedPaths.add(conflict.keptCopyPath);
    }

    function inConflict(relative: string): boolean {
        for (let current = relative; current; current = parent(current)) {
            if (protectedPaths.has(current)) return true;
        }
        return false;
    }

    const identities = new Set<string>();
    // Never start a second sync for a new local file inside another pair.
    for (const [relative, entry] of local) {
        if (entry.type === 'file') identities.add(`${entry.device}:${entry.inode}`);
        let known = relative;
        while (!ownership.has(known)) known = parent(known);
        if (ownership.get(known) === 'linked' && (!base.has(relative) || !remote.has(relative))) {
            throw new Error(`Save the unsynced copy of ${relative} in ${pair.localPath} before linking this folder.`);
        }
    }

    const hiddenParents = new Set<string>();
    let retryAfterSync = false;
    // Process descendants first. A folder with any remaining child stays put.
    const candidates = [...remote.keys()].filter(p => !selected.has(p)).sort((a, b) => b.length - a.length);
    for (const relative of candidates) {
        signal?.throwIfAborted();
        if (selected.has(relative)) continue;
        const item = remote.get(relative)!;
        const previous = oldByUid.get(item.uid);
        const here = local.get(relative);
        const agreed = base.get(relative);
        const policy = ownership.get(relative);
        if (policy !== 'ignored') {
            const moved = (previous && previous.path !== relative && local.has(previous.path)) ||
                (!here && agreed && identities.has(`${agreed.localDevice}:${agreed.localInode}`));
            if (moved || (here && (!agreed || inConflict(relative) ||
                !(await releaseCopy(db, pair, here, agreed, item, signal))))) {
                if (policy === 'linked') {
                    throw new Error(`Check the offline copy of ${relative} in ${pair.localPath} before linking this folder.`);
                }
                // An upload, rename or conflict still needs the actual remote
                // node and its ancestors. Never invent a second remote folder.
                includeParents(selected, relative);
                retryAfterSync = true;
                continue;
            }
            if (!here && agreed) db.deleteBaseRow(pair.id, relative);
        }
        local.delete(relative);
        base.delete(relative);
        remote.delete(relative);
        includeParents(hiddenParents, relative);
    }
    // A missing partial directory is not proof that the user deleted every
    // child. Restore the selected subtree and leave the hidden children alone.
    const missing = new Set([...hiddenParents].filter(dir => remote.has(dir) && !local.has(dir)));
    if (missing.size) {
        for (const relative of base.keys()) {
            for (let dir = relative; dir; dir = parent(dir)) {
                if (!missing.has(dir)) continue;
                if (!local.has(relative) && remote.has(relative)) base.delete(relative);
                break;
            }
        }
    }
    return retryAfterSync;
}
