// Loaded by functions.exec. Read the next batch for the chat running the session.
async function relay({ read, save, state, ack = {} }) {
    // Acknowledge only data the chat used on a previous pass.
    const next = { ...state };
    if (Number.isInteger(ack.main)) next.main = Math.max(state.main, ack.main);
    if (Number.isInteger(ack.visual)) next.visual = Math.max(state.visual ?? 0, ack.visual);
    if (ack.covered?.length) next.covered = [...new Set([...(state.covered ?? []), ...ack.covered])];
    if (JSON.stringify(next) !== JSON.stringify(state)) await save(next);

    const { blocks, ...result } = await read(next.main, next.visual ?? 0);
    return { ...result, own: blocks.filter(block => block.seq > next.main) };
}

return relay;
