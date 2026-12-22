/*! Elvin Ace - office/history.js: undo/redo command stack shared by every office editor.
    A command is { label, undo(), redo(), merge? } and is pushed AFTER it was applied (or run with exec()).
    Commands with the same `merge` key within `mergeMs` collapse into one step (typing, nudging, dragging). */

export class History {
  constructor({ limit = 200, onChange = () => {} } = {}) {
    this.limit = limit;
    this.onChange = onChange;
    this.undoStack = [];
    this.redoStack = [];
    this.busy = false;
  }

  push(cmd) {
    if (this.busy) return;
    cmd.time = performance.now();
    const last = this.undoStack[this.undoStack.length - 1];
    if (cmd.merge && last && last.merge === cmd.merge && cmd.time - last.time < (cmd.mergeMs || 1200)) {
      last.redo = cmd.redo;
      last.time = cmd.time;
      last.label = cmd.label || last.label;
    } else {
      this.undoStack.push(cmd);
      if (this.undoStack.length > this.limit) this.undoStack.shift();
    }
    this.redoStack = [];
    this.onChange(cmd, "push");
  }

  exec(cmd) {
    this.busy = true;
    try { cmd.redo(); } finally { this.busy = false; }
    this.push(cmd);
  }

  undo() {
    const cmd = this.undoStack.pop();
    if (!cmd) return false;
    this.busy = true;
    try { cmd.undo(); } finally { this.busy = false; }
    this.redoStack.push(cmd);
    this.onChange(cmd, "undo");
    return true;
  }

  redo() {
    const cmd = this.redoStack.pop();
    if (!cmd) return false;
    this.busy = true;
    try { cmd.redo(); } finally { this.busy = false; }
    this.undoStack.push(cmd);
    this.onChange(cmd, "redo");
    return true;
  }

  get canUndo() { return this.undoStack.length > 0; }
  get canRedo() { return this.redoStack.length > 0; }
  get nextUndo() { return this.undoStack[this.undoStack.length - 1]?.label || ""; }
  get nextRedo() { return this.redoStack[this.redoStack.length - 1]?.label || ""; }

  clear() {
    this.undoStack = [];
    this.redoStack = [];
    this.onChange(null, "clear");
  }
}

/** A command that swaps whole-state snapshots (strings or cloned objects) through `apply(state)`. */
export function snapshotCommand(label, before, after, apply, merge = null) {
  return { label, merge, undo: () => apply(before), redo: () => apply(after) };
}
