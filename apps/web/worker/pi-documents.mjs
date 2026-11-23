// Bound the number of stored deltas Pi must replay when a personal workspace wakes.
export const checkpointWhen = (_value, _ops, info) => info.deltasSinceBase >= 31;
