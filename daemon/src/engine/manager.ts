import type { EventScheduler, ProtonDriveClient } from '@protontech/drive-sdk';
import { watch, type FSWatcher } from 'chokidar';
import { randomUUID } from 'node:crypto';
import fsp from 'node:fs/promises';
import path from 'node:path';

import { dataDir, VERSION } from '../config.js';
import { DriveMount, checkMountOverlap } from '../drive/mount.js';
import { requireWritableFolder } from '../drive/folders.js';
import type { DriveSession } from '../drive/session.js';
import { getLogger } from '../log.js';
import { SyncDatabase } from './db.js';
import { compileExcludes, validatePattern } from './exclude.js';
import type { Progress } from './execute.js';
import { isIgnoredName } from './localScan.js';
import { PairSyncer } from './pair.js';
import { MANAGED_ID, type Availability } from './types.js';
import type { Conflict, HistoryFilter, Pair, SyncEvent } from './types.js';

const logger = getLogger('manager');

/** Local changes are bursty; wait for quiet before acting on them. */
const LOCAL_DEBOUNCE_MS = 2_000;
/** Backstop cycle, in case an event or filesystem notification is missed. */
const PERIODIC_SYNC_MS = 15 * 60_000;
/** The SDK's 5xx circuit breaker cools down after one minute. */
const TRANSIENT_RETRY_MS = 60_000;

export type Status = {
    version: string;
    loggedIn: boolean;
    email: string | null;
    paused: boolean;
    online: boolean;
    activity: (Progress & { pairId: string }) | null;
    offlineStorage: { status: string; error: string | null; conflicts: number; pending: number } | null;
    pairs: Array<{
        id: string;
        localPath: string;
        remotePath: string;
        remoteUid: string;
        enabled: boolean;
        excludes: string[];
        status: string;
        lastSyncAt: number | null;
        error: string | null;
        stats: PairSyncer['stats'];
    }>;
};

/**
 * Owns every pair: their watchers, their schedules, and the shared Drive event
 * subscription. Everything the D-Bus layer exposes goes through here.
 */
export class SyncManager {
    private readonly db = new SyncDatabase();
    private syncers = new Map<string, PairSyncer>();
    /** Pair updates/removals share a barrier until cancellation has unwound. */
    private pairMutations = new Map<string, Promise<void>>();
    private watchers = new Map<string, FSWatcher>();
    private debounces = new Map<string, NodeJS.Timeout>();
    private scheduler?: EventScheduler;
    private periodic?: NodeJS.Timeout;
    private transientRetry?: NodeJS.Timeout;
    private abort = new AbortController();
    private online = true;
    private verifiedRoot?: string;

    private activity: (Progress & { pairId: string }) | null = null;
    private paused: boolean;
    private statusListeners: Array<(status: Status) => void> = [];
    private notifyListeners: Array<(kind: 'info' | 'warning' | 'error', title: string, body: string) => void> = [];
    private emitTimer?: NodeJS.Timeout;

    readonly mount: DriveMount;

    constructor(private readonly session: DriveSession) {
        this.mount = new DriveMount(session, {
            db: this.db, watched: true,
            set: (...args) => this.setAvailability(...args),
        }, (scope, enable) => {
            if (enable) this.scheduler?.addScope(scope);
            else if (![...this.syncers.values()].some(s => s.pair.treeEventScopeId === scope)) {
                this.scheduler?.removeScope(scope);
            }
        });
        this.paused = this.db.getSetting('paused') === '1';
    }

    private async setAvailability(
        root: string, pairId: string, uid: string, rule: Availability, validate: () => void,
    ): Promise<void> {
        await this.mutatePair(pairId, async () => {
            validate();
            if (!this.session.isLoggedIn()) throw new Error('Sign in to change offline availability.');
            let pair = this.db.listPairs().find(p => p.id === pairId);
            if (pairId === MANAGED_ID && !pair) {
                if (rule === 'automatic') return;
                const localPath = path.join(dataDir, '.halyard', 'offline');
                const parent = path.dirname(localPath);
                await fsp.mkdir(parent, { recursive: true, mode: 0o700 });
                if (await fsp.realpath(parent) !== parent) throw new Error('Check the offline storage path.');
                // Never adopt unknown files from an earlier database.
                await fsp.mkdir(localPath, { mode: 0o700 });
                pair = { id: MANAGED_ID, managed: true, localPath, remoteUid: root,
                    remotePath: 'My Files', enabled: true, excludes: [], treeEventScopeId: null,
                    eventCursor: null, seeded: false, createdAt: Date.now(), lastSyncAt: null };
                this.db.insertPair(pair);
                this.verifiedRoot = root;
                this.ensureSyncer(pair);
                this.startWatching(pair);
            }
            if (!pair?.enabled || (pair.managed && pair.remoteUid !== root)) {
                throw new Error('Check the account and enable the folder pair first.');
            }
            const syncer = this.syncers.get(pair.id);
            if (!syncer) throw new Error('Start folder sync first.');
            if ((this.db.availabilityRules(pair.id).get(uid) ?? 'automatic') === rule) return;
            await syncer.cancel();
            try {
                validate();
                this.db.setAvailability(pair.id, uid, rule);
            } finally {
                void this.runSync(syncer);
            }
        });
    }

    private refreshManaged(): void {
        const managed = this.syncers.get(MANAGED_ID);
        if (managed) void this.runSync(managed);
    }

    onStatusChanged(listener: (status: Status) => void): void {
        this.statusListeners.push(listener);
    }

    onNotify(listener: (kind: 'info' | 'warning' | 'error', title: string, body: string) => void): void {
        this.notifyListeners.push(listener);
    }

    private notify(kind: 'info' | 'warning' | 'error', title: string, body: string): void {
        for (const listener of this.notifyListeners) {
            try {
                listener(kind, title, body);
            } catch (error) {
                // Same containment as status listeners: a broken notification
                // channel must not unwind the sync that triggered it.
                logger.error('Notify listener failed', error);
            }
        }
    }

    /**
     * Status is emitted on a short timer rather than synchronously: transfer
     * progress fires continuously, and pushing every update straight onto the
     * bus would flood it for no visible benefit.
     */
    private scheduleEmit(): void {
        if (this.emitTimer) {
            return;
        }
        this.emitTimer = setTimeout(() => {
            this.emitTimer = undefined;
            const status = this.getStatus();
            for (const listener of this.statusListeners) {
                try {
                    listener(status);
                } catch (error) {
                    logger.error('Status listener failed', error);
                }
            }
        }, 250);
    }

    async start(): Promise<void> {
        if (!this.session.isLoggedIn()) {
            logger.info('Not signed in; sync is idle until sign-in completes');
            this.scheduleEmit();
            return;
        }

        // start() runs again after a sign-in, so clear anything a previous
        // call left behind rather than stacking a second timer on top.
        if (this.periodic) {
            clearInterval(this.periodic);
            this.periodic = undefined;
        }

        for (const pair of this.db.listPairs()) {
            this.ensureSyncer(pair);
            if (pair.enabled) {
                this.startWatching(pair);
            }
        }

        await this.startEventScheduler();

        this.periodic = setInterval(() => {
            void this.syncAll();
        }, PERIODIC_SYNC_MS);

        void this.syncAll();
        this.scheduleEmit();
    }

    /**
     * Subscribes to Drive events. The SDK decides the polling cadence. Proton
     * requires event-based sync and treats independent polling as abuse, so we
     * let the scheduler drive rather than inventing our own interval.
     */
    private async startEventScheduler(): Promise<void> {
        if (this.scheduler) {
            return;
        }
        try {
            const client = this.session.getClient();
            this.scheduler = await client.getEventScheduler(async (scopeId: string) => {
                await this.mount.events(scopeId);
                const affected = [...this.syncers.values()].filter(
                    (syncer) => syncer.pair.treeEventScopeId === scopeId && syncer.pair.enabled,
                );
                for (const syncer of affected) {
                    if (!(await this.runSync(syncer))) {
                        break;
                    }
                }
            });

            if (this.mount.scope) this.scheduler.addScope(this.mount.scope);
            for (const syncer of this.syncers.values()) {
                if (syncer.pair.treeEventScopeId) {
                    this.scheduler.addScope(syncer.pair.treeEventScopeId);
                }
            }
        } catch (error) {
            logger.error('Could not start the Drive event scheduler', error);
        }
    }

    private ensureSyncer(pair: Pair): PairSyncer {
        const existing = this.syncers.get(pair.id);
        if (existing) {
            existing.updatePair(pair);
            return existing;
        }
        const syncer = new PairSyncer(
            pair,
            this.db,
            this.session.getClient(),
            (progress) => {
                // An SDK callback can arrive while a removed pair unwinds.
                if (this.syncers.get(pair.id) !== syncer) {
                    return;
                }
                if (!progress && this.activity?.pairId !== pair.id) {
                    return;
                }
                this.activity = progress ? { ...progress, pairId: pair.id } : null;
                this.scheduleEmit();
            },
            () => this.scheduleEmit(),
        );
        this.syncers.set(pair.id, syncer);
        return syncer;
    }

    private startWatching(pair: Pair): void {
        this.mount.localChanged();
        if (this.watchers.has(pair.id)) {
            return;
        }
        const isExcluded = compileExcludes(pair.excludes ?? []);

        const watcher = watch(pair.localPath, {
            ignoreInitial: true,
            persistent: true,
            followSymlinks: false,
            // Wait for writes to settle: syncing a file mid-save uploads a
            // truncated copy and then has to upload it again.
            awaitWriteFinish: { stabilityThreshold: 1_500, pollInterval: 200 },
            ignored: (target: string) => {
                // Excluded trees should not be watched. Otherwise a busy
                // folder like a build directory wakes the daemon constantly
                // just for its changes to be discarded.
                const relative = path.relative(pair.localPath, target);
                if (!relative || relative.startsWith('..')) {
                    return false;
                }
                const parts = relative.split(path.sep);
                return parts.some(isIgnoredName) || isExcluded(parts.join('/'));
            },
        });

        watcher.on('all', () => this.onLocalChange(pair.id));
        watcher.on('error', (error) => logger.warn(`Watcher for pair ${pair.id} failed: ${error}`));
        this.watchers.set(pair.id, watcher);
        logger.info(`Watching ${pair.localPath}`);
    }

    private stopWatching(pairId: string): void {
        this.mount.localChanged();
        const watcher = this.watchers.get(pairId);
        if (watcher) {
            void watcher.close();
            this.watchers.delete(pairId);
        }
        const timer = this.debounces.get(pairId);
        if (timer) {
            clearTimeout(timer);
            this.debounces.delete(pairId);
        }
    }

    private onLocalChange(pairId: string): void {
        this.mount.localChanged();
        const existing = this.debounces.get(pairId);
        if (existing) {
            clearTimeout(existing);
        }
        this.debounces.set(
            pairId,
            setTimeout(() => {
                this.debounces.delete(pairId);
                const syncer = this.syncers.get(pairId);
                if (syncer) {
                    void this.runSync(syncer);
                }
            }, LOCAL_DEBOUNCE_MS),
        );
    }

    private scheduleTransientRetry(): void {
        if (this.transientRetry || this.paused || !this.session.isLoggedIn()) {
            return;
        }
        this.transientRetry = setTimeout(() => {
            this.transientRetry = undefined;
            void this.syncAll();
        }, TRANSIENT_RETRY_MS);
    }

    private clearTransientRetry(): void {
        if (this.transientRetry) {
            clearTimeout(this.transientRetry);
            this.transientRetry = undefined;
        }
    }

    private async runSync(syncer: PairSyncer): Promise<boolean> {
        if (this.syncers.get(syncer.pair.id) !== syncer ||
            this.paused || !syncer.pair.enabled || !this.session.isLoggedIn()) {
            return true;
        }
        if (syncer.pair.managed && this.verifiedRoot !== syncer.pair.remoteUid) {
            try {
                const root = await this.session.getClient().getMyFilesRootFolder();
                if (this.syncers.get(MANAGED_ID) !== syncer || this.abort.signal.aborted) return true;
                if (root.uid !== syncer.pair.remoteUid) {
                    syncer.status = 'error';
                    syncer.error = 'Sign in to the account that owns the offline files.';
                    this.scheduleEmit();
                    return true;
                }
                this.verifiedRoot = root.uid;
            } catch {
                this.scheduleTransientRetry();
                this.online = false;
                this.scheduleEmit();
                return false;
            }
        }
        const before = syncer.status;
        await syncer.sync(this.abort.signal);
        // syncAll and event callbacks hold snapshots of the syncer list. A
        // removal must retire those references as well as the map entry.
        if (this.syncers.get(syncer.pair.id) !== syncer) {
            return true;
        }
        // A first seed can establish the scope after startEventScheduler ran.
        // Shared volumes need registering too, at the SDK's own cadence.
        if (syncer.pair.treeEventScopeId) {
            this.scheduler?.addScope(syncer.pair.treeEventScopeId);
        }

        if (syncer.transientFailure) {
            this.online = false;
            this.scheduleTransientRetry();
            this.scheduleEmit();
            return false;
        }

        if (!this.online) {
            this.online = true;
            this.clearTransientRetry();
        }

        if (syncer.status === 'error' && before !== 'error' && syncer.error) {
            this.notify('error', 'Sync problem', `${path.basename(syncer.pair.localPath)}: ${syncer.error}`);
        }
        this.scheduleEmit();
        return true;
    }

    async syncAll(pairId?: string): Promise<void> {
        const targets = pairId
            ? [this.syncers.get(pairId)].filter((value): value is PairSyncer => !!value)
            : [...this.syncers.values()];
        // Sequential on purpose: pairs share one API session and one rate
        // limit, and hammering Drive from several pairs at once is exactly
        // what gets a client throttled.
        for (const syncer of targets) {
            if (!(await this.runSync(syncer))) {
                break;
            }
        }
    }

    // ---- Operations exposed over D-Bus

    listPairs(): Pair[] {
        return this.db.listPairs().filter(pair => !pair.managed);
    }

    /**
     * Rejects patterns we cannot honour. Silently dropping a pattern could
     * send a folder to Drive that the user meant to keep private.
     */
    private checkExcludes(patterns: string[] | undefined): string[] {
        const cleaned = (patterns ?? []).map((pattern) => pattern.trim()).filter(Boolean);
        for (const pattern of cleaned) {
            const problem = validatePattern(pattern);
            if (problem) {
                throw new Error(`Exclusion "${pattern}": ${problem}`);
            }
        }
        return cleaned;
    }

    /**
     * Drops recorded state for paths that have just become excluded.
     *
     * Keeping it would mean that un-excluding later runs a three-way merge
     * against a base that stopped tracking reality while the folder was
     * ignored. A file deleted locally during that time would then be
     * deleted on Drive. Discarding it makes un-excluding a plain merge, which
     * can create conflicts but can never delete.
     */
    private purgeExcludedBase(pairId: string, patterns: string[]): void {
        if (patterns.length === 0) {
            return;
        }
        const isExcluded = compileExcludes(patterns);
        let purged = 0;
        for (const entryPath of this.db.getBase(pairId).keys()) {
            if (isExcluded(entryPath)) {
                this.db.deleteBaseEntry(pairId, entryPath);
                purged += 1;
            }
        }
        if (purged > 0) {
            logger.info(`Pair ${pairId}: dropped ${purged} recorded entries now covered by exclusions`);
        }
    }

    async addPair(input: {
        localPath: string;
        remoteUid: string;
        remotePath: string;
        excludes?: string[];
        createRemote?: boolean;
        remoteName?: string;
    }): Promise<Pair> {
        // Check before writing anything: creating the syncer needs a Drive
        // client, and failing after the insert would leave an orphaned pair.
        if (!this.session.isLoggedIn()) {
            throw new Error('Sign in to Proton Drive before adding a folder pair');
        }

        // Validate the local side first. When we are about to create the
        // remote folder, doing so only once the local target is known good
        // means a rejected local path never strands an empty folder in Drive.
        const localPath = await this.validateTarget(input.localPath, input.remoteUid, input.remotePath);
        const excludes = this.checkExcludes(input.excludes);

        let remoteUid = input.remoteUid;
        let remotePath = input.remotePath;
        if (input.createRemote && !remoteUid) {
            const name = input.remoteName?.trim() || path.basename(localPath);
            ({ remoteUid, remotePath } = await this.createRootFolder(name));
        }
        if (!remoteUid) {
            throw new Error('remoteUid is required');
        }
        remotePath = (await requireWritableFolder(this.session.getClient(), remoteUid)).path;

        // If these exact folders were paired before and the state was kept,
        // pick up where we left off rather than starting from scratch. A
        // freshly created remote folder has a brand-new uid, so this never
        // matches for the create-remote case.
        const revived = this.db.findRemovedPair(localPath, remoteUid);
        let pair: Pair;
        if (revived) {
            logger.info(`Reviving previously removed pair for ${localPath}`);
            this.db.markPairRemoved(revived.id, false);
            this.db.updatePair(revived.id, { excludes, remotePath });
            this.purgeExcludedBase(revived.id, excludes);
            pair = { ...revived, enabled: true, excludes, remotePath };
        } else {
            pair = {
                id: `p_${randomUUID().slice(0, 8)}`,
                localPath,
                remoteUid,
                remotePath,
                enabled: true,
                excludes,
                treeEventScopeId: null,
                eventCursor: null,
                seeded: false,
                createdAt: Date.now(),
                lastSyncAt: null,
            };
            this.db.insertPair(pair);
        }

        const syncer = this.ensureSyncer(pair);
        this.startWatching(pair);
        void this.runSync(syncer);

        this.scheduleEmit();
        this.refreshManaged();
        return pair;
    }

    /**
     * Creates a folder at the top level of My Files and returns its uid and
     * display path. Used when a pair is set up against a local folder that has
     * no counterpart on Drive yet. The daemon creates one instead of making
     * the user pre-create it by hand.
     */
    private async createRootFolder(rawName: string): Promise<{ remoteUid: string; remotePath: string }> {
        const name = rawName.trim();
        if (!name) {
            throw new Error('Cannot work out a name for the new Proton Drive folder');
        }
        const client = this.session.getClient();
        const root = await client.getMyFilesRootFolder();
        const node = await client.createFolder(root.uid, name);
        logger.info(`Created Proton Drive folder /${name} for a new pair`);
        return { remoteUid: node.uid, remotePath: `/${name}` };
    }

    /**
     * Checks a prospective pair target and returns the resolved local path.
     * Overlapping pairs would fight over the same files, so they are refused.
     */
    private async validateTarget(
        rawLocalPath: string,
        remoteUid: string,
        remotePath: string,
        ignorePairId?: string,
    ): Promise<string> {
        const localPath = path.resolve(rawLocalPath.replace(/^~(?=$|\/)/, process.env.HOME ?? '~'));

        await checkMountOverlap(localPath);
        const stats = await fsp.stat(localPath).catch(() => null);
        if (!stats) {
            await fsp.mkdir(localPath, { recursive: true });
        } else if (!stats.isDirectory()) {
            throw new Error(`${localPath} is not a folder`);
        }

        await checkMountOverlap(localPath);
        for (const existing of this.db.listPairs()) {
            if (existing.id === ignorePairId) {
                continue;
            }
            if (
                existing.localPath === localPath ||
                localPath.startsWith(existing.localPath + path.sep) ||
                existing.localPath.startsWith(localPath + path.sep)
            ) {
                throw new Error(`${localPath} overlaps the existing pair for ${existing.localPath}`);
            }
            if (existing.remoteUid === remoteUid) {
                throw new Error(`${remotePath} is already synced to ${existing.localPath}`);
            }
        }

        return localPath;
    }

    /** Serializes changes to one pair while leaving other pairs independent. */
    private async mutatePair<T>(id: string, operation: () => Promise<T>): Promise<T> {
        const previous = this.pairMutations.get(id);
        let release!: () => void;
        const finished = new Promise<void>(resolve => { release = resolve; });
        this.pairMutations.set(id, finished);
        try {
            // With no predecessor, run immediately so RemovePair aborts its
            // active transfer before yielding. A failed predecessor still
            // releases this resolve-only barrier for subsequent operations.
            if (previous) await previous;
            return await operation();
        } finally {
            release();
            if (this.pairMutations.get(id) === finished) this.pairMutations.delete(id);
        }
    }

    /**
     * Applies changes to a pair. Re-pointing it discards its recorded sync
     * state: the next sync merges both sides as new, preserving differing files
     * as conflicts rather than deleting either copy.
     */
    async updatePair(id: string, patch: Partial<Pair>): Promise<Pair> {
        return this.mutatePair(id, () => this.applyPairUpdate(id, patch));
    }

    private async applyPairUpdate(id: string, patch: Partial<Pair>): Promise<Pair> {
        // Re-read after acquiring the mutation barrier. getPair also returns
        // hidden retained rows, which must not be updated or watched again.
        const existing = this.db.listPairs().find(pair => pair.id === id);
        if (!existing || existing.managed) {
            throw new Error(`No such pair: ${id}`);
        }

        if (patch.excludes !== undefined) {
            patch = { ...patch, excludes: this.checkExcludes(patch.excludes) };
        }

        const wantsLocal = patch.localPath !== undefined;
        const wantsRemote = patch.remoteUid !== undefined;
        let nextLocalPath = existing.localPath;

        if (wantsLocal || wantsRemote) {
            const context = await requireWritableFolder(
                this.session.getClient(), patch.remoteUid ?? existing.remoteUid,
            );
            patch = { ...patch, remotePath: context.path };
            nextLocalPath = await this.validateTarget(
                patch.localPath ?? existing.localPath,
                patch.remoteUid ?? existing.remoteUid,
                patch.remotePath ?? existing.remotePath,
                id,
            );
        }

        const retargeted =
            nextLocalPath !== existing.localPath ||
            (wantsRemote && patch.remoteUid !== existing.remoteUid);
        const excludesChanged =
            patch.excludes !== undefined &&
            JSON.stringify(existing.excludes ?? []) !== JSON.stringify(patch.excludes);

        // The watcher holds the old path; stop it before anything moves.
        this.stopWatching(id);

        const syncer = this.syncers.get(id);
        if (syncer && (retargeted || excludesChanged)) {
            // About to discard the pair's recorded state. A cycle still in
            // flight decided against that state and would write base rows
            // back on top of the clear. Stop it and wait before touching
            // anything.
            await syncer.cancel();
        }

        this.db.updatePair(id, { ...patch, localPath: nextLocalPath });

        if (retargeted) {
            logger.info(`Pair ${id} re-targeted; discarding stale sync state`);
            this.db.clearAvailability(id);
            this.db.clearBase(id);
            this.db.clearRemoteNodes(id);
            this.db.updatePair(id, { treeEventScopeId: null, eventCursor: null, lastSyncAt: null, seeded: false });
        }

        if (patch.excludes !== undefined) {
            this.purgeExcludedBase(id, patch.excludes);
            // Exclusions are applied while enumerating, so the stored remote
            // view reflects the old patterns. Relaxing them would otherwise
            // leave newly-included folders permanently invisible.
            if (excludesChanged) {
                logger.info(`Pair ${id}: exclusions changed, re-enumerating the remote folder`);
                this.db.clearRemoteNodes(id);
                this.db.updatePair(id, { seeded: false, treeEventScopeId: null, eventCursor: null });
            }
        }

        const updated = this.db.getPair(id)!;
        syncer?.updatePair(updated);
        if (retargeted && syncer) {
            syncer.stats = { pending: 0, conflicts: 0, filesUp: 0, filesDown: 0, bytesUp: 0, bytesDown: 0 };
        }

        if (updated.enabled) {
            this.startWatching(updated);
            if (syncer) {
                void this.runSync(syncer);
            }
        }

        this.scheduleEmit();
        if (retargeted) this.refreshManaged();
        return updated;
    }

    async removePair(id: string, deleteLocalState: boolean): Promise<void> {
        if (id === MANAGED_ID) throw new Error('Change offline availability in Halyard Drive.');
        return this.mutatePair(id, () => this.performPairRemoval(id, deleteLocalState));
    }

    private async performPairRemoval(id: string, deleteLocalState: boolean): Promise<void> {
        this.stopWatching(id);
        const syncer = this.syncers.get(id);
        // Detach first so queued cycles and late progress cannot revive it.
        this.syncers.delete(id);
        if (this.activity?.pairId === id) {
            this.activity = null;
        }
        this.scheduleEmit();

        // Keep the state intact until in-flight operations have unwound.
        // Otherwise the executor can write base/history rows after deletion.
        if (syncer) await syncer.cancel();
        if (syncer?.pair.treeEventScopeId) {
            const stillUsed = [...this.syncers.values()].some(
                (other) => other.pair.id !== id && other.pair.treeEventScopeId === syncer.pair.treeEventScopeId,
            );
            if (!stillUsed && this.mount.scope !== syncer.pair.treeEventScopeId) {
                this.scheduler?.removeScope(syncer.pair.treeEventScopeId);
            }
        }
        if (deleteLocalState) {
            this.db.deletePair(id);
        } else {
            // Keep the sync state but hide the pair. Re-adding the same folders
            // then resumes from what we already know instead of re-hashing and
            // re-transferring the lot. The user's files are untouched either way.
            this.db.markPairRemoved(id, true);
        }
        this.refreshManaged();
        this.scheduleEmit();
    }

    setPaused(paused: boolean): void {
        this.paused = paused;
        this.db.setSetting('paused', paused ? '1' : '0');
        if (paused) {
            this.clearTransientRetry();
        }
        if (!paused) {
            void this.syncAll();
        }
        this.scheduleEmit();
    }

    isPaused(): boolean {
        return this.paused;
    }

    listConflicts(pairId?: string): Conflict[] {
        return this.db.listConflicts(pairId);
    }

    listHistory(filter: HistoryFilter): SyncEvent[] {
        return this.db.listEvents(filter);
    }

    clearHistory(pairId?: string): void {
        this.db.clearEvents(pairId);
    }

    async resolveConflict(id: string, resolution: 'keepLocal' | 'keepRemote' | 'dismiss'): Promise<void> {
        const conflict = this.db.getConflict(id);
        if (!conflict) {
            throw new Error(`No such conflict: ${id}`);
        }
        const pair = this.db.getPair(conflict.pairId);
        if (!pair) {
            this.db.deleteConflict(id);
            return;
        }

        if (resolution === 'keepLocal' && conflict.keptCopyPath && conflict.keptCopyPath !== conflict.path) {
            // Promote the preserved local copy over the remote version.
            const kept = path.join(pair.localPath, conflict.keptCopyPath);
            const target = path.join(pair.localPath, conflict.path);
            await fsp.rename(kept, target);
            this.db.deleteBaseEntry(pair.id, conflict.path);
            this.db.deleteBaseEntry(pair.id, conflict.keptCopyPath);
        } else if (resolution === 'keepRemote' && conflict.keptCopyPath && conflict.keptCopyPath !== conflict.path) {
            // The remote version already holds the canonical path; retire the copy.
            const kept = path.join(pair.localPath, conflict.keptCopyPath);
            await fsp.rm(kept, { force: true }).catch(() => undefined);
            this.db.deleteBaseEntry(pair.id, conflict.keptCopyPath);
        }

        this.db.deleteConflict(id);
        const syncer = this.syncers.get(pair.id);
        if (syncer) {
            syncer.stats.conflicts = this.db.countConflicts(pair.id);
            void this.runSync(syncer);
        }
        this.scheduleEmit();
    }

    getStatus(): Status {
        const account = this.session.isLoggedIn();
        const managed = this.syncers.get(MANAGED_ID);
        return {
            version: VERSION,
            loggedIn: account,
            email: this.cachedEmail,
            paused: this.paused,
            online: this.online,
            activity: this.activity,
            offlineStorage: managed ? {
                status: this.paused ? 'paused' : managed.status,
                error: managed.error,
                conflicts: this.db.countConflicts(MANAGED_ID),
                pending: managed.stats.pending,
            } : null,
            pairs: this.listPairs().map((pair) => {
                const syncer = this.syncers.get(pair.id);
                return {
                    id: pair.id,
                    localPath: pair.localPath,
                    remotePath: pair.remotePath,
                    remoteUid: pair.remoteUid,
                    enabled: pair.enabled,
                    excludes: pair.excludes,
                    status: !pair.enabled ? 'paused' : this.paused ? 'paused' : (syncer?.status ?? 'idle'),
                    lastSyncAt: pair.lastSyncAt,
                    error: syncer?.error ?? null,
                    stats: syncer?.stats ?? {
                        pending: 0,
                        conflicts: this.db.countConflicts(pair.id),
                        filesUp: 0,
                        filesDown: 0,
                        bytesUp: 0,
                        bytesDown: 0,
                    },
                };
            }),
        };
    }

    private cachedEmail: string | null = null;

    setEmail(email: string | null): void {
        this.cachedEmail = email;
        this.scheduleEmit();
    }

    /** Called after a successful sign-in, to bring everything online. */
    async onSignedIn(): Promise<void> {
        this.abort = new AbortController();
        await this.start();
    }

    /**
     * Called on sign-out. Stops all activity and drops the syncers, which hold
     * a Drive client bound to the session that no longer exists.
     */
    onSignedOut(): void {
        this.abort.abort();
        this.clearTransientRetry();
        this.online = true;
        if (this.periodic) {
            clearInterval(this.periodic);
            this.periodic = undefined;
        }
        for (const id of [...this.watchers.keys()]) {
            this.stopWatching(id);
        }
        this.syncers.clear();
        this.verifiedRoot = undefined;
        this.scheduler = undefined;
        this.activity = null;
        this.cachedEmail = null;
        this.scheduleEmit();
    }

    async stop(): Promise<void> {
        await this.mount.stop();
        this.abort.abort();
        this.clearTransientRetry();
        if (this.periodic) {
            clearInterval(this.periodic);
        }
        if (this.emitTimer) {
            // A pending emit firing after db.close() would throw inside the
            // timer callback; nothing useful can be emitted during shutdown.
            clearTimeout(this.emitTimer);
            this.emitTimer = undefined;
        }
        for (const id of [...this.watchers.keys()]) {
            this.stopWatching(id);
        }
        this.syncers.clear();
        this.db.close();
    }
}
