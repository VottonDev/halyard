import type { SyncDatabase } from '../engine/db.js';
import { compileExcludes } from '../engine/exclude.js';
import { isIgnoredName } from '../engine/localScan.js';
import { MANAGED_ID, type Availability } from '../engine/types.js';

export type OfflineBindings = {
    db: SyncDatabase;
    watched?: boolean;
    set(root: string, pairId: string, uid: string, rule: Availability, validate: () => void): Promise<void>;
};

type Entry = { parent?: string | null; name: string };

/** Follow the current Drive hierarchy up to the nearest computer folder.
 * A pair is a separate consent boundary, even when My Files is pinned. */
export class AvailabilityView {
    private readonly roots;
    private readonly rules = new Map<string, Map<string, 'online' | 'offline'>>();

    constructor(private db: SyncDatabase, private root: string, private entries: Map<string, Entry>) {
        this.roots = new Map(db.listPairs().filter(pair => !pair.managed).map(pair => [pair.remoteUid, { id: pair.id, excludes: compileExcludes(pair.excludes) }]));
    }

    resolve(uid: string) {
        const chain: string[] = [];
        const names: string[] = [];
        const seen = new Set<string>();
        let cursor = uid;
        while (cursor !== this.root && !this.roots.has(cursor)) {
            const entry = this.entries.get(cursor);
            if (!entry?.parent || seen.has(cursor)) throw new Error('Refresh the folder and try again.');
            seen.add(cursor);
            chain.push(cursor);
            names.unshift(entry.name);
            cursor = entry.parent;
        }
        chain.push(cursor);
        const pair = this.roots.get(cursor);
        const pairId = pair?.id ?? MANAGED_ID;
        let rules = this.rules.get(pairId);
        if (!rules) {
            rules = this.db.availabilityRules(pairId);
            this.rules.set(pairId, rules);
        }
        const excluded = names.some(isIgnoredName) || !!(pair && pair.excludes(names.join('/')));
        const inherited = chain.find(id => rules.has(id));
        const offline = !excluded && (inherited ? rules.get(inherited) === 'offline' : !!pair);
        const rule: Availability = rules.get(uid) ?? 'automatic';
        return { pairId, linked: !!pair, excluded, offline, rule, relative: names.join('/') };
    }
}
