import { randomUUID } from 'node:crypto';
import { DriveEventType } from '@protontech/drive-sdk';
import type { DriveSession } from './session.js';

type Change = { seq: number; uid: string; parent?: string; removed: boolean };
type State = { revoked?: boolean; scope: string; epoch: string; cursor?: string; seq: number; changes: Change[] };
type Listing<T> = { epoch: string; seq: number; entries: T[] };

// Keep one encrypted cursor and a bounded change history per My Files root.
// An old snapshot outside the history window is re-listed only on demand.
const HISTORY = 4096;

export class MountCache<T extends { uid: string; parent?: string }> {
    private state: State;
    private readonly key: string;
    private updating?: Promise<void>;
    private readonly invalid = new Set<string>();
    private readonly deleted = new Set<string>();
    private readonly checked = new Map<string, string>();

    // Rebuild once per event batch. The history is bounded, and a restore
    // supersedes an earlier deletion of the same node.
    private apply(state: State) {
        this.state = state;
        this.checked.clear();
        this.deleted.clear();
        for (const change of state.changes) {
            if (change.removed) this.deleted.add(change.uid);
            else this.deleted.delete(change.uid);
        }
    }

    constructor(private session: DriveSession, root: string, scope: string, private signal: AbortSignal) {
        this.key = 'events:' + root;
        this.state = { scope, epoch: randomUUID(), seq: 0, changes: [] };
    }

    get scope() { return this.state.scope; }
    get revoked() { return this.state.revoked; }
    get version() { return this.state.cursor ? this.state.epoch + ':' + this.state.seq : undefined; }

    current(version: string, parent: string, items: Map<string, T>) {
        const { epoch, seq, changes } = this.state;
        if (this.invalid.has(parent) || !this.state.cursor || !version.startsWith(epoch + ':')) return false;
        if (this.checked.get(parent) === version) return true;
        const last = Number(version.slice(epoch.length + 1));
        const current = last >= seq - changes.length && last <= seq && !changes.some(change =>
            change.seq > last && (change.parent === parent || items.get(change.uid)?.parent === parent));
        if (current) this.checked.set(parent, version);
        return current;
    }

    assertAvailable() {
        if (this.revoked) throw new Error('This drive is no longer available.');
    }

    removed(uid: string) {
        return this.deleted.has(uid);
    }

    async init() {
        const saved = await this.session.mountMetadata?.<State>(this.key);
        if ((saved?.cursor || saved?.revoked) && (!this.scope || this.scope === saved.scope)) this.apply(saved);
        // Capture the initial cursor before listing. Later mounts can use the
        // saved cursor immediately while the scheduler catches up.
        if (!this.state.cursor && this.scope) await this.update();
        this.assertAvailable();
        return !!saved?.cursor;
    }

    update(): Promise<void> {
        return this.updating ??= this.consume().finally(() => { this.updating = undefined; });
    }

    private async consume() {
        if (!this.scope || this.signal.aborted) return;
        const state = { ...this.state, changes: [...this.state.changes] };
        try {
            for await (const event of this.session.getClient().iterateEvents(state.scope, state.cursor, this.signal)) {
                this.signal.throwIfAborted();
                if (event.type === DriveEventType.TreeRemove) {
                    await this.revoke();
                    return;
                }
                if (event.type === DriveEventType.TreeRefresh ||
                    ('nodeUid' in event && event.type !== DriveEventType.NodeDeleted &&
                        !event.isTrashed && !event.parentNodeUid)) {
                    state.epoch = randomUUID();
                    state.seq = 0;
                    state.changes = [];
                } else if ('nodeUid' in event) {
                    state.changes.push({ seq: ++state.seq, uid: event.nodeUid, parent: event.parentNodeUid,
                        removed: event.type === DriveEventType.NodeDeleted || event.isTrashed });
                    if (state.changes.length > HISTORY * 2) state.changes = state.changes.slice(-HISTORY);
                }
                if (event.eventId && event.eventId !== 'none') state.cursor = event.eventId;
            }
            if (this.signal.aborted || !state.cursor || (state.cursor === this.state.cursor &&
                state.epoch === this.state.epoch && state.seq === this.state.seq)) return;
            if (!this.state.cursor) {
                state.epoch = randomUUID();
                state.revoked = false;
            }
            state.changes = state.changes.slice(-HISTORY);
            // Never persist a newer cursor without the matching invalidations.
            await this.session.mountMetadata?.(this.key, state);
            this.apply(state);
        } catch (error) {
            if (error instanceof Error && (error.name === 'UnsubscribeFromEventsSourceError' ||
                error.constructor.name === 'UnsubscribeFromEventsSourceError')) await this.revoke();
            // Keep the old cursor. Only the SDK scheduler initiates retries.
        }
    }

    private async revoke() {
        this.state = { scope: this.scope, epoch: randomUUID(), seq: 0, changes: [], revoked: true };
        await this.session.mountMetadata?.(this.key, this.state).catch(() => {});
    }

    async invalidate(parent: string) {
        if (!parent || parent.startsWith('local:')) return;
        this.checked.delete(parent);
        this.invalid.add(parent);
        const saved = await this.read(parent).catch(() => undefined);
        if (saved && !Array.isArray(saved)) {
            await this.session.mountMetadata?.('list:' + parent, { ...saved, epoch: '' }).catch(() => {});
        }
    }

    async read(parent: string) {
        this.assertAvailable();
        return this.session.mountMetadata?.<Listing<T> | T[]>('list:' + parent);
    }

    async list(parent: string, cached: Listing<T> | T[] | undefined,
        fetchAll: () => Promise<T[]>, fetchNodes: (uids: string[]) => Promise<T[]>) {
        const { epoch, seq, changes, cursor } = this.state;
        const usable = !this.invalid.has(parent) && cached && !Array.isArray(cached) && cursor && cached.epoch === epoch &&
            cached.seq <= seq && cached.seq >= seq - changes.length;
        let entries: T[];
        if (usable) {
            if (cached.seq === seq) return cached.entries;
            const latest = new Map<string, Change>();
            for (const change of changes) if (change.seq > cached.seq) latest.set(change.uid, change);
            // A delete may omit the parent. A move has only the new parent.
            // Removing the UID from old listings handles both cases.
            entries = cached.entries.filter(item => !latest.has(item.uid));
            const wanted = [...latest.values()].filter(c => !c.removed && c.parent === parent);
            if (!wanted.length && entries.length === cached.entries.length) return cached.entries;
            if (wanted.length) entries.push(...await fetchNodes(wanted.map(c => c.uid)));
        } else {
            entries = await fetchAll();
        }
        this.signal.throwIfAborted();
        this.assertAvailable();
        // Stamp the cursor from before the request so racing events are replayed.
        await this.session.mountMetadata?.('list:' + parent, { epoch, seq, entries }).catch(() => {});
        this.invalid.delete(parent);
        return entries;
    }
}
