import { createHash } from 'node:crypto';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { pipeline } from 'node:stream/promises';

import { IGNORED_NAMES, IGNORED_PREFIXES, IGNORED_SUFFIXES } from '../config.js';
import { getLogger } from '../log.js';
import type { BaseEntry, LocalItem, RemoteItem } from './types.js';

const logger = getLogger('scan');

export function isIgnoredName(name: string): boolean {
    if (IGNORED_NAMES.has(name)) {
        return true;
    }
    if (IGNORED_SUFFIXES.some((suffix) => name.endsWith(suffix))) {
        return true;
    }
    return IGNORED_PREFIXES.some((prefix) => name.startsWith(prefix));
}

/**
 * SHA-1 of the file's contents.
 *
 * SHA-1 specifically because that is what Drive stores in a revision's
 * `claimedDigests`, so using the same algorithm lets us compare local and
 * remote content without downloading anything.
 */
export async function hashFile(absolutePath: string, signal?: AbortSignal): Promise<string | null> {
    try {
        const hash = createHash('sha1');
        await pipeline(fs.createReadStream(absolutePath), hash, { signal });
        return hash.digest('hex');
    } catch (error) {
        if (signal?.aborted) {
            throw error;
        }
        logger.warn(`Could not hash ${absolutePath}: ${error}`);
        return null;
    }
}

// Bound the filesystem queue and pay one promise per batch. Keep results in
// readdir order so completion timing cannot change the order of the sync plan.
const STAT_BATCH = 32;

type ScanEntry = { absolute: string; relative: string; stats?: fs.Stats };

function readStats(files: ScanEntry[]): Promise<void> {
    if (!files.length) return Promise.resolve();
    return new Promise(resolve => {
        let pending = files.length;
        for (const file of files) {
            fs.lstat(file.absolute, (error, stats) => {
                // A file can vanish between readdir and lstat.
                if (!error) file.stats = stats;
                if (--pending === 0) resolve();
            });
        }
    });
}

/**
 * Walks a pair's local directory.
 *
 * Symlinks are skipped rather than followed: following them invites cycles and
 * would silently pull files from outside the pair into Drive.
 */
export async function scanLocal(
    root: string,
    isExcluded: (relativePath: string) => boolean = () => false,
    signal?: AbortSignal,
): Promise<Map<string, LocalItem>> {
    const items = new Map<string, LocalItem>();

    async function walk(directory: string, prefix: string): Promise<void> {
        signal?.throwIfAborted();
        let entries: fs.Dirent[];
        try {
            entries = await fsp.readdir(directory, { withFileTypes: true });
        } catch (error) {
            signal?.throwIfAborted();
            logger.warn(`Could not read ${directory}: ${error}`);
            return;
        }

        let index = 0;
        while (index < entries.length) {
            const batch: ScanEntry[] = [];
            while (index < entries.length && batch.length < STAT_BATCH) {
                signal?.throwIfAborted();
                const entry = entries[index++];
                if (isIgnoredName(entry.name) || entry.isSymbolicLink()) continue;
                const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
                if (isExcluded(relative)) continue;
                batch.push({ absolute: path.join(directory, entry.name), relative });
                // Don't hold stale sibling metadata while descending a subtree.
                if (entry.isDirectory()) break;
            }
            signal?.throwIfAborted();
            await readStats(batch);
            for (const { absolute, relative, stats } of batch) {
                signal?.throwIfAborted();
                if (!stats || !(stats.isDirectory() || stats.isFile())) continue;
                const folder = stats.isDirectory();
                items.set(relative, {
                    path: relative,
                    type: folder ? 'folder' : 'file',
                    mtime: Math.floor(stats.mtimeMs),
                    size: folder ? 0 : stats.size,
                    inode: Number(stats.ino),
                    device: Number(stats.dev),
                });
                if (folder) await walk(absolute, relative);
            }
        }
    }

    await walk(root, '');
    return items;
}

/**
 * Fills in content hashes, but only where a sync decision actually depends on
 * one. Hashing every file on every cycle would make large pairs unusable, so
 * we hash these cases:
 *
 *   - a file whose timestamp or size no longer matches the base, where the
 *     hash distinguishes an edit from a timestamp-only change, or compares
 *     competing edits (size-changing unilateral edits need no hash); and
 *   - a file that appeared on both sides at once, where the hash decides
 *     whether it is a conflict at all.
 */
export async function fillRequiredHashes(
    root: string,
    local: Map<string, LocalItem>,
    base: Map<string, BaseEntry>,
    remote: Map<string, RemoteItem>,
    signal?: AbortSignal,
): Promise<void> {
    const needed: LocalItem[] = [];
    let remoteByUid: Map<string, RemoteItem> | undefined;
    let baseByIdentity: Map<string, BaseEntry[]> | undefined;
    const identity = (device: number | null, inode: number | null): string => `${device ?? '?'}:${inode ?? '?'}`;
    const identityMatches = (item: LocalItem): BaseEntry[] => {
        if (!baseByIdentity) {
            baseByIdentity = new Map();
            for (const entry of base.values()) {
                if (entry.type === 'file' && entry.localInode !== null) {
                    const key = identity(entry.localDevice, entry.localInode);
                    const matches = baseByIdentity.get(key) ?? [];
                    matches.push(entry);
                    baseByIdentity.set(key, matches);
                }
            }
        }
        return baseByIdentity.get(identity(item.device, item.inode)) ?? [];
    };

    for (const item of local.values()) {
        if (item.type !== 'file') {
            continue;
        }
        const baseEntry = base.get(item.path);
        if (baseEntry) {
            if (item.mtime !== baseEntry.localMtime || item.size !== baseEntry.localSize) {
                if (baseEntry.type === 'file' && item.size !== baseEntry.localSize) {
                    const remoteItem = remote.get(item.path);
                    // A size change already proves a local edit. Skip the hash only
                    // for ordinary same-path files with no competing remote edit.
                    // A missing path can be a remote rename: detectMoves rewrites
                    // paths later, so retain the hash if the uid still exists.
                    const remoteDeleted = !remoteItem || remoteItem.trashed;
                    if (!remoteByUid) {
                        remoteByUid = new Map();
                        for (const candidate of remote.values()) {
                            remoteByUid.set(candidate.uid, candidate);
                        }
                    }
                    const uidMoved = remoteByUid.get(baseEntry.remoteUid)?.path !== baseEntry.path
                        && remoteByUid.has(baseEntry.remoteUid);
                    const remoteUnchanged = remoteItem?.type === 'file'
                        && remoteItem.uid === baseEntry.remoteUid
                        && remoteItem.revisionUid === baseEntry.remoteRevisionUid;
                    // A local move can replace a deleted destination that still
                    // has a base row. Its source, rather than this stale row,
                    // determines equality after detectMoves. Keep all identity
                    // matches conservative in the presence of hardlinks.
                    const localMoved = identityMatches(item).some(entry => entry.path !== item.path);
                    if (!uidMoved && !localMoved && (remoteDeleted || remoteUnchanged)) {
                        continue;
                    }
                }
                needed.push(item);
            }
        } else if (remote.has(item.path)) {
            needed.push(item);
        } else {
            // Local renames also acquire a base/remote entry in detectMoves.
            // Hash changed moved files now, while their filesystem path is real.
            const previous = identityMatches(item).at(-1);
            if (previous && (item.mtime !== previous.localMtime || item.size !== previous.localSize)) {
                needed.push(item);
            }
        }
    }

    if (needed.length === 0) {
        return;
    }
    logger.debug(`Hashing ${needed.length} file(s)`);

    // Bounded concurrency: hashing is I/O bound, but letting it run unbounded
    // over a large folder starves the rest of the daemon.
    const CONCURRENCY = 4;
    let index = 0;
    async function worker(): Promise<void> {
        while (index < needed.length) {
            signal?.throwIfAborted();
            const item = needed[index++];
            item.hash = await hashFile(path.join(root, item.path), signal);
        }
    }
    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, needed.length) }, worker));
}
