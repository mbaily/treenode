# Using the Batch / Context Planner for Nearby Errands

The **Batch Planner** (the stacked-layers icon in the top bar, or `/planner`) turns ordinary `#hashtags` in your tree into a live errand planner — without needing GPS, maps, or lat/long coordinates.

This guide walks from the **simplest 2-minute setup** to the **most advanced multi-stop workflows**. You can stop at whichever level fits your needs and ignore the rest.

---

## Level 1 — Basic shop tags (simplest setup)

**Goal:** Tag a few items in your tree with shop hashtags and see them grouped by shop.

1. In your tree, add hashtags to your tasks:
   - `Buy batteries #kmart`
   - `Buy milk #coles`
   - `Buy print paper #officeworks`
2. Click the **Planner** icon in the top bar (or open `/planner`).
3. In **Contexts & Tag Rules** (auto-opened the first time), add your shops under **Contexts**:
   - Name: `Kmart` · Tags: `#kmart` · Cost: `1` → **Add context**
   - Name: `Coles` · Tags: `#coles` · Cost: `1` → **Add context**
   - Name: `Officeworks` · Tags: `#officeworks` · Cost: `1` → **Add context**

You immediately get one card per shop with checkboxes linked directly to your tree nodes. Clicking any task name opens that node; ticking its checkbox updates the real node in the tree and removes it from the active plan.

### Choosing how to show overlapping tasks

Open **Contexts & Tag Rules → Display mode**. Each Planner profile remembers its own choice.

- **All matching groups** is the default. With **Any tag (OR)** selected, `Buy batteries #kmart #coles` appears under both Kmart and Coles. Checking it off in either group completes it everywhere. The summary counts it once.
- **Optimised stops** assigns each task to one stop and lists unused matching stops under **Alternatives**. Choose this mode for the cost and route examples below.

**Tag matching** controls which contexts qualify in either mode. With **All tags (AND)**, a context must cover every recognised tag on the item.

> **Note:** Ordinary hashtags that aren't registered on any context (like `#urgent` or `#ideas`) are ignored by the planner, so your existing tags won't clutter it.

---

## Level 2 — Tagging a whole list at once (Inheritance & overrides)

**Goal:** Avoid repeating `#coles` on 15 grocery items.

Put the hashtag on a **parent node** and leave the children untagged:

```text
Groceries #coles
  Milk
  Eggs #urgent
  Bread
  Socks #kmart
```

With **Inherit context tags from parent nodes** on (the default):
- `Milk`, `Eggs #urgent`, and `Bread` inherit `#coles` from `Groceries #coles` and roll up into **one expandable group** under `Coles` (`Groceries — Milk · Eggs · Bread`).
- `Socks #kmart` has its own recognised errand tag (`#kmart`), so it **overrides (shadows)** the parent's `#coles` and appears under `Kmart` instead.
- If `Groceries #coles` has a checkbox and you check it off, all of its *inherited* children leave the plan automatically, while overridden items like `Socks #kmart` stay active.

Click `▸` on a grouped row to expand and tick off individual children, or turn off **Group inherited sibling items** in **Contexts & Tag Rules** if you prefer every child shown flat.

---

## Level 3 — Categories, shopping centres & aliases (Automatic minimum stops)

**Goal:** Write `#supermarket` or `#hardware` when any chain will do, write `#woolies` as shorthand, and let the planner pick the **fewest stops** that cover everything.

### 1. Shopping centres / multi-tag contexts
A single context can cover multiple tags. For example, if one shopping centre has several chains:
- `Northland`: `#coles #kmart #officeworks #northland`
- `Local Woolworths`: `#woolworths`
- `Local Bunnings`: `#bunnings`

### 2. Parent tags (Implies)
Under **Contexts & Tag Rules → Parent tags (implies)**, add category rules:
- `#coles` → `#supermarket`
- `#woolworths` → `#supermarket`
- `#aldi` → `#supermarket`
- `#bunnings` → `#hardware`
- `#mitre10` → `#hardware`

Now any context providing `#coles` or `#woolworths` automatically satisfies `#supermarket`.

### 3. Tag aliases (Synonyms)
Under **Tag aliases**, map nicknames or common typos to their canonical tag:
- `#woolies` = `#woolworths`
- `#woolworth` = `#woolworths`

### How the planner chooses optimised stops
Suppose your open tasks are:
- `Milk #supermarket`
- `Batteries #kmart`
- `Paper #officeworks`

In **All matching groups**, milk appears under both `Northland` and `Local Woolworths`. In **Optimised stops**, the planner picks `Northland` because it covers all three items and lists `Local Woolworths` under **Alternatives**.

---

## Level 4 — Representing distance / effort with Cost (No GPS needed)

**Goal:** Prefer nearby or quick stops over far-away shopping centres unless the far trip covers enough errands to be worth it.

Every context has a numeric **Cost** (default `1`). In **Optimised stops**, the planner maximises **items covered ÷ cost**:

| Context | Tags | Cost | Meaning |
|---|---|---:|---|
| `Corner Woolworths` | `#woolworths` | `0.5` | 2-minute walk |
| `Local Coles` | `#coles` | `1` | Short drive |
| `Northland` | `#coles #kmart #officeworks #bunnings` | `3` | Big trip / parking hassle |

- If you only need `Milk #supermarket`: `Corner Woolworths` (`1 / 0.5 = 2.0`) beats `Local Coles` (`1 / 1 = 1.0`) and `Northland` (`1 / 3 = 0.33`), so it sends you to `Corner Woolworths`.
- If you need `#supermarket`, `#kmart`, `#officeworks`, and `#bunnings`: `Northland` covers 4 items for cost `3` (`4 / 3 = 1.33`), beating separate trips!

You can use cost to model **driving time**, **distance**, **parking hassle**, or **online shipping fees**.

---

## Level 5 — Errands without a set shop (Flexible tags & `Needs assignment`)

**Goal:** Capture general errands like `Post parcel #errand` or `Withdraw cash #bank` that don't belong to a fixed shop yet.

1. In **Contexts & Tag Rules → Flexible tags**, add `#errand` and `#bank`.
2. Tag nodes anywhere in your tree:
   - `Post parcel #errand`
   - `Withdraw cash #bank`
3. In the planner, these appear in the blue **Needs assignment** panel at the top.
4. Type a destination (with autocomplete from your saved contexts and previously typed places) and click **Set** — or use **All at… → Assign all** for a grouped list of inherited items.

**Smart name merging:** If you assign `Post parcel #errand` to `northland` (or `Northland.`), capitalisation and punctuation are normalised so it merges directly into your existing `Northland` stop card rather than creating a duplicate stop. Click **Unassign** on any assigned item to send it back to **Needs assignment**.

---

## Level 6 — Running an actual trip (`Reorder`, `Pin`, `Done here ✓`, `Revisit`, `New session`)

**Goal:** Adapt your plan live as you move from shop to shop, deal with out-of-stock items, and start fresh next trip.

### Ordering & pinning stops
- Click **Reorder** at the top of the planner to show `↑` / `↓` arrows on every stop card and arrange your own route order (saved across reloads and synced across devices).
- While in **Reorder** mode, use **Pin context or ad-hoc bucket** (or click **Pin** on any context in **Alternatives** or **Contexts & Tag Rules**) to force a stop you're already going to into the plan. In **Optimised stops**, pinned stops take matching errands first. In **All matching groups**, the other matching stops keep those errands too.

### Leaving a stop with unfinished items (`Done here ✓` → `Revisit`)
1. Tick off everything you bought at `Corner Woolworths`.
2. If `Avocados #supermarket` was out of stock, leave it unchecked and click **Done here ✓** on `Corner Woolworths`.
3. `Corner Woolworths` is ruled out **only for the items still open when you left** (any brand-new `#supermarket` item you add later can still go there!).
   - If another shop covers `Avocados #supermarket` (like `Local Coles`), it automatically shifts there.
   - If **nowhere else** covers it, `Corner Woolworths` comes back highlighted in orange with a **Revisit** badge.
4. If you try it again and still can't get it, click **Still skipped ✓** — the item moves to **Unmatched / Deferred** for the rest of the session.
5. Made a mistake? Expand **Visited this session** and click **Undo**.
6. Ready for a new day or errand run? Click **New session** to clear visits, stop order, and step progress (your contexts, tag rules, paused items, and hidden items are kept).

---

## Level 7 — Deferring without deleting (`Pause`, `Muted tags`, `Hide until edited`)

**Goal:** Temporarily clear noise from the planner without modifying or deleting your tree nodes.

- **Pause a single item:** Click **Pause** on any row. It moves to the collapsed **Paused & Hidden** section until you click **Resume**.
- **Mute an entire shop/tag:** In **Contexts & Tag Rules → Muted tags**, click any recognised tag chip (e.g. `#ikea`) to mute all items using that tag (including new ones you add later). Click the chip again (or `×` in **Paused & Hidden**) to unmute.
  - If an item is both individually paused and has a muted tag, both must be resumed to bring it back.
- **Hide until edited (`×`):** Click `×` on an item to dismiss it from the planner without ticking or deleting it. The planner stores a fingerprint of the item — the moment you edit the node's name, notes, tags, or parent name, it **automatically reappears**. You can also restore it manually from **Paused & Hidden**.

---

## Level 8 — Scoping & namespacing large databases (`Scope query` & `Tag prefix`)

**Goal:** Keep reference notes, someday/maybe trees, or non-errand hashtags out of the planner.

### 1. Scope query
At the top of the planner, enter any standard `treenode` query in **Scope query** and click **Apply**:
- `completed=false` — only nodes with an unchecked checkbox (ignores plain reference notes)
- `type:Task` — only Task nodes
- `-#someday -#archive` — exclude someday/archive branches
- `children:"Errands" OR #errand` — restrict to a specific subtree plus `#errand`

Ancestor tag inheritance still reads tags from uncompleted parent nodes even when the parent itself doesn't match the scope query (for example, a plain `Groceries #supermarket` folder with `Task` children under `scope_query: completed=false`).

### 2. Optional tag prefix
If your database uses lots of general hashtags and you want errand/location tags strictly separated, set **Optional tag prefix** (under **Contexts & Tag Rules → Namespace & Inheritance**) to e.g. `loc/` or `@`:
- With prefix `loc/`, only tags like `#loc/coles`, `#loc/supermarket`, `#loc/errand` participate in the planner; `#coles` or `#home` are completely ignored.

---

## Level 9 — Multi-stop moves & handoffs (`->` / `→` Ordered steps)

**Goal:** Plan errands that must happen in a specific order across two or more places — like picking something up at A and dropping it off at B.

Write `->` (or `→`) with spaces around it between place tags in a node's name:

```text
Move 1 Sharpie #loyolacrt -> #hawkerst
Pick up parcel #postoffice -> Drop at #mumshouse
Return drill #garage -> #bunnings -> #garage
```

How the planner handles ordered steps:
1. **Legs:** Each arrow-separated group becomes a step `(1/2)`, `(2/2)`, etc. Multiple tags inside one group still mean "any of these" (e.g. `Buy gift #kmart #bigw -> #mumshouse`).
2. **Enforced order:** Step 2 is always scheduled at or after Step 1's stop. Later steps appear dimmed with a badge showing what they wait for (`after Loyola Crt`, `assign previous step`, or `blocked`).
3. **Automatic repeat visits (`Pass 2`):** If you have a round-trip (`#garage -> #bunnings -> #garage`) or opposing moves (`#a -> #b` and `#b -> #a`), the planner automatically inserts a **Pass 2** card for the second visit so every leg stays in valid order.
4. **Advancing progress:** Click **Done step ✓** on the active step `(1/2)` to advance to `(2/2)` (use **Undo step** if you clicked early). Clicking **Done step ✓** on the final step ticks the node's checkbox (if it has one) and clears leg progress.
5. **Safe `Done here ✓`:** Marking a stop visited only rules out *active* legs — a dimmed Step 2 waiting on Step 1 is never prematurely skipped.

---

## Level 10 — Full example: a Saturday errand run

Combining everything together in one database:

**Contexts:**
- `Corner Woolies` (`#woolworths`, cost `0.5`)
- `Northland` (`#coles #kmart #officeworks #postoffice #northland`, cost `2.5`)
- `Bunnings` (`#bunnings`, cost `1.5`)
- `Home` (`#home`, cost `0.5`, **Pinned**)
- `Mum's House` (`#mumshouse`, cost `1`)

**Tag Rules:**
- **Parent tags:** `#coles → #supermarket`, `#woolworths → #supermarket`, `#bunnings → #hardware`
- **Aliases:** `#woolies = #woolworths`
- **Flexible tags:** `#errand`, `#bank`
- **Scope query:** `-#someday`

**Tree nodes:**
```text
Groceries #supermarket
  Milk
  Bread
  Coffee #woolies
Buy screws #hardware
Buy HDMI cable #officeworks
Buy socks #kmart
Withdraw cash #bank
Deliver spare charger #home -> #mumshouse
Return library book #home -> #northland -> #home
```

**What the planner builds in Optimised stops mode**
1. **Needs assignment:** `Withdraw cash #bank` → you type `Northland` → merges into the `Northland` stop.
2. **Suggested plan:**
   - **Home** *(Pinned)*: `(1/2) Deliver spare charger`, `(1/3) Return library book`
   - **Corner Woolies** *(cost 0.5)*: `Groceries` group (`Milk · Bread · Coffee`) — beats Northland for groceries because `Coffee #woolies` requires Woolworths and cost `0.5` is cheap!
   - **Northland** *(cost 2.5)*: `Buy HDMI cable`, `Buy socks`, `Withdraw cash`, `(2/3) Return library book` *(waiting: after Home)*
   - **Bunnings** *(cost 1.5)*: `Buy screws`
   - **Mum's House**: `(2/2) Deliver spare charger` *(waiting: after Home)*
   - **Home** *(Pass 2)*: `(3/3) Return library book` *(waiting: after Northland)*

---

## Quick Reference

| Want to… | Do this |
|---|---|
| Tag one task for a shop | Add `#coles` to the node name (or manual tags) |
| Tag a whole list of tasks | Put `#supermarket` on the parent node; children inherit it |
| Override a parent's tag on one child | Add another recognised tag like `#kmart` to that child |
| Prefer closer/easier stops | Give closer contexts a lower **Cost** (e.g. `0.5` vs `3`) |
| Map categories (`#coles` counts as `#supermarket`) | Add `#coles → #supermarket` under **Parent tags (implies)** |
| Map nicknames/typos | Add `#woolies = #woolworths` under **Tag aliases** |
| Pick a shop on the fly | Add `#errand` under **Flexible tags**, then assign in **Needs assignment** |
| Move something from A to B | Write `#a -> #b` (spaces around `->`) in the node name |
| Leave a shop with an out-of-stock item | Click **Done here ✓** (shifts to another shop, or **Revisit**) |
| Defer one task / one whole shop | Click **Pause** on the task, or mute the tag under **Muted tags** |
| Hide a task until you edit it | Click `×` on the task |
| Restrict planner to unchecked tasks only | Set **Scope query** to `completed=false` |
| Start fresh next trip | Click **New session** |
