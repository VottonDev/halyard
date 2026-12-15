/** Shared plans count all products. Split plans have a separate Drive allowance. */
export function parseStorage(payload: unknown) {
    const user = (payload as { User?: Record<string, unknown> } | null)?.User;
    const split = user?.MaxBaseSpace !== undefined;
    const used = split ? user?.UsedDriveSpace : user?.UsedSpace;
    const total = split ? user?.MaxDriveSpace ?? user?.MaxSpace : user?.MaxSpace;
    if (typeof used !== 'number' || !Number.isSafeInteger(used) || used < 0 ||
        typeof total !== 'number' || !Number.isSafeInteger(total) || total <= 0) {
        throw new Error('Storage usage is unavailable.');
    }
    return { used, total, split };
}
