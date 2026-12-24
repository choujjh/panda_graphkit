# Panda GraphKit code review

Reviewed November 4, 2026. Covers the working tree reviewed in this chat, including local Maya wrapper changes. Line references describe that snapshot and may shift after edits. This document records findings and proposals; it does not implement fixes.

Priorities: **P1** = high-impact correctness or usability issue; **P2** = normal-priority defect. Refactoring suggestions are listed separately from defects.

## Overall assessment

The separation between expression parsing, typed graphs, and backend integration is sensible. The main architectural weakness is that several paths independently maintain related state: graph edges and variable references, cached plugs, scene mutations, and UI subscriptions. Consolidating those responsibilities is more valuable than merely splitting large files.

## Graph and backend findings

### P1 — Constant folding mutates shared values

- Location: `src/panda_graphkit/graph/expression/compiler.py:469`.
- Folding overwrites the first input constant instead of creating a replacement. That constant may also supply other expressions or exported variables.
- Reproduced with `a = 2; b = a + 3; c = a * 4`: the surviving constant becomes `20`, including the value referenced by `a`. Expected values are `2`, `5`, and `8`.
- Treat constants as immutable and create a new constant for each folded result.

### P1 — Graph rewrites leave variables pointing to deleted nodes

- Locations: `graph/core/graph.py:163` and `graph/expression/compiler.py:295`, under `src/panda_graphkit/`.
- Collapsing a single-input operation reconnects graph edges but does not update compiler variable references. Flattening implements separate remapping logic.
- Reproduced with `x = 2 + 3`: `x` still references the deleted operation node after optimization.
- Introduce one replacement operation that updates graph edges and exported references, and use it across optimization passes.

### P1 — Connection ownership is split across objects

- Locations: `src/panda_graphkit/graph/core/graph.py:109` and `:501`.
- `Graph.connect()` registers the edge while `Connection.__init__()` independently mutates both ports. Connecting a second source to a destination retains the old edge; disconnecting the old source then clears the destination's newer connection.
- Reproduced with a small graph outside Maya.
- Make `Graph` the sole owner of connection mutations. Explicitly replace or reject an existing destination connection.

### P1 — Maya backend imports missing helpers

- Location: `src/panda_graphkit/integrations/maya/backend.py:24`.
- The reviewed backend imports `node_exists` and `delete_node` from `panda_graphkit.maya`, but the reviewed package exports neither. Backend import will fail once its dependencies load.
- This finding includes local wrapper changes; recheck it against the latest exports before fixing.
- Update the backend to the current wrapper API or restore deliberate compatibility exports.

### P2 — Mock backend has drifted from its contract

- Location: `src/panda_graphkit/graph/backend/mock_backend.py:19`.
- `MockBackend` lacks `resolve_reference` and `_map_variables`; instantiation raises `TypeError`. Its `_create_nodes()` also returns `None`, which is incompatible with `build_graph()`.
- Implement a usable in-memory backend and shared backend contract tests. No tracked test source files were present in the reviewed checkout.

### Duplication and architecture improvements

- **Descriptor updates:** Prefer `dataclasses.replace` over handwritten copy methods. `Signature.replace_names()` in `graph/core/operation.py:147` currently drops `commutative=True`.
- **Operation handling:** Share operation resolution, signature checking, and graph-node construction between binary expressions and function calls. Keep syntax-specific traversal separate.
- **Trivial helpers:** Consolidate or remove identical `kwargs_to_dict()` functions in `utils.py:19` and `maya/node_wrapper.py:398`.
- **Optional UI dependencies:** Load UI exports lazily in `maya/__init__.py:19` so importing graph wrappers does not also import PySide2 widgets.

## Node wrapper findings

All locations in this section refer to `src/panda_graphkit/maya/node_wrapper.py`.

### ~~P1 — Recursive value access sometimes targets the parent~~

Resolved. Recursive reads and writes use the current plug for command paths, types, enum labels, and locks. Maya 2024 checks passed for compound array elements containing strings, enums, and matrices, including lock restoration after an invalid label.

### ~~P1 — Hashes change on rename~~

Resolved. `Node` and `Attr` now keep stable hashes across renames. Maya tests passed for separate wrappers, dictionary lookups, set membership, and compound array indices.

### ~~P1 — Reading a sparse array can silently return incorrect values~~

Resolved in `21dfda8`. `Attr._get_value()` now uses `getExistingArrayAttributeIndices()` to read only existing elements. `.value` still returns a list in logical index order. Use `get_indicies()` for the indices themselves.

Maya 2024 checks passed for an empty array, indices `[3, 7, 15]` populated out of order, and indices `[3, 15]` after removing the middle element.

### ~~P2 — Shortened paths to nested compound attributes~~

Resolved. `_OMUtils.get_child_plug()` now resolves `node.attr.doubleAttr` and `node.attr.double3Attr.doubleAttr` to the same plug. Maya 2024 checks passed for short names, nested compounds, sibling isolation, and independent array indices.

### ~~P2 — Temporary unlocking is not exception-safe~~

Resolved. `connect()`, `disconnect()`, `_set_value()`, and `freeze_transforms()` use `_temporarily_unlocked()` to restore plug locks even when an operation fails. Nested `Container` contexts restore both `lock` and `lockUnpublished` to their values on entry.

Maya 2024 standalone checks passed for partial unlock failures, exceptions during operations, and all four container lock combinations.

### P2 — Attribute cache invalidation (partially resolved)

- ~~Adding or deleting attributes leaves cached wrappers and the top-level list stale.~~ Successful `Node.add_attr()` and `Node.delete_attr()` calls now clear both caches on that instance.
- ~~A forced refresh can retain deleted attribute paths.~~ `get_top_level_attribute_list(re_cache=True)` clears both caches before rebuilding. It shares `Node.clear_attr_cache()` with the edit methods and the deleted-node guard.

**Remaining limitations**

- Separate `Node` wrappers for the same Maya object have independent caches. Clear each other affected wrapper manually.
- After external attribute edits or structural undo/redo, call `node.clear_attr_cache()` before the next lookup.
- Clearing a cache does not update previously returned `Attr` references. Reacquire affected attributes after deletion or recreation.
- `Attr.remove_index()` does not explicitly invalidate cached array elements. Clear the node cache and reacquire affected elements after removal or shifting.

### ~~P2 — Broken public-method branches~~

| Method | Problem | Suggested correction |
| --- | --- | --- |
| ~~`delete_node():833`~~ | ~~`clean=False` deletes the node and continues accessing it.~~ | Fixed by returning immediately after deletion. |
| ~~`disconnect():1481`~~ | ~~`children=True` calls nonexistent `Attr.get_connection_list()`.~~ | Fixed by using `Attr.get_connections()` for both parent and children. |
| ~~`remove_index():1819`~~ | ~~Removing the last or only element with `shift_down=False` does nothing.~~ | Fixed by removing the requested element before the shifting loop. |
| ~~`add_attr():743`~~ | ~~Non-enum strings call nonexistent `AttrTypes.hasattr()` and `AttrTypes.getattr()`.~~ | Fixed by looking up enum members by name and raising `ValueError` for unknown names. |

### Architecture improvements

Keep the public `Node` and `Attr` interface, but extract internal responsibilities for:

1. Plug resolution and cache ownership.
2. Value conversion and recursive traversal.
3. Undoable mutations and temporary state restoration.

Splitting the module without consolidating these behaviors would preserve the inconsistencies.

## UI findings

All locations in this section refer to `src/panda_graphkit/maya/ui.py`.

### P1 — Removed array rows are not destroyed

- Location: `_refresh_array_children():512`.
- Obsolete widgets are removed from the layout and dropped from `child_widgets`, but are neither hidden nor deleted. They can remain visible and retain jobs targeting removed attributes.
- Clear their jobs, hide them, and call `deleteLater()`.
- Isolated checks confirmed that removed rows are neither hidden nor scheduled for deletion.

### P2 — The add button discards its new editor

- Location: `_add_to_array():475`.
- Constructs an `AttributeWidget` without parenting, storing, or inserting it, then refreshes from existing Maya indices. There is no retained pending-row state despite the method's description.
- Either explicitly create the Maya element or retain a pending editor until its first write. Validate exact element-materialization behavior in Maya.

### ~~P2 — Clicking Delete on an empty array raises `IndexError`~~

Resolved. `AttributeWidget` disables Delete when the array is empty. `_delete_from_array()` checks for existing indices before selecting the last element.

Maya 2024 checks passed for an initially empty array, deletion at sparse indices, repeated deletion after the last element, and re-enabling Delete on refresh after adding an element.

### P2 — Stored connection state never resets

- Location: `_update_properties():352`.
- `self.is_connected = self._is_connected() or self.is_connected` permanently retains a previous true value. Other code independently queries `_is_connected()`, creating conflicting representations.
- Derive state from the attribute; keep any explicit inherited override separate. The stale true value was reproduced in isolation.

### P2 — Failed writes can leave unsaved values displayed

- Location: `write_value():472`.
- Calls `Attr.set()` without rereading the result. That wrapper can reject a write and only warn. Numeric editors also ignore attribute-specific limits.
- Refresh after write attempts and configure editors from attribute constraints.

### P2 — Read-error handling still fails for numeric editors

- Location: `_build_field():403`.
- A caught `RuntimeError` substitutes `None`, which is then passed to `int()` or a numeric widget's `setValue()`.
- Represent unavailable values explicitly, disable the editor, and display an appropriate status.

### Duplication and architecture improvements

- **Child-editor factory:** Construction is repeated in `_build_children()`, `_add_to_array()`, and `_refresh_array_children()` with different parenting and bookkeeping. Use one creation path.
- **Subscription lifecycle:** Base dialogs and attribute widgets manage script jobs differently. `AttributeWidget.showEvent()` clears jobs twice. Define a consistent show/hide/destroy lifecycle.
- **Enum parsing:** Explicit enum-value parsing is duplicated between the UI and `Attr._set_value()`. Share a label/value mapping helper.
- **Palette encapsulation:** `PaletteCellWidget` directly accesses the grid's `_color` and `.table`. Expose public color and selection methods instead.

## Suggested implementation order

1. Fix shared constant mutation, dangling variable references, and connection invariants.
2. Resolve backend imports and restore a functional mock backend.
3. Fix plug-local value access, stable identity, and exception-safe locks.
4. Repair UI row ownership and array actions.
5. Consolidate factories, cache policies, enum parsing, and subscription lifecycle.

## Validation and regression coverage

Graph reproductions ran with Python 3.14 and a minimal review backend. UI checks extracted individual methods and used lightweight stand-ins; they did not exercise Qt rendering or Maya callbacks. Maya-specific findings were reviewed statically, not verified in a running Maya scene.

Recommended regression cases:

- Shared constants across multiple expressions and exported variables after each optimization pass.
- Replacing and removing graph connections while checking both port and graph bookkeeping.
- Backend instantiation and build-contract checks.
- Nested string, enum, and matrix values; sparse arrays with nonzero logical indices.
- Wrapper dictionary/set membership across renames.
- Failed operations on locked plugs; attribute deletion/recreation and undo/redo.
- Empty-array deletion, adding pending rows, removed-row destruction, and script-job cleanup.
- UI disconnect/reconnect state, rejected writes, and unavailable numeric values.
