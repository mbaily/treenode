/**
 * Core data types matching SQLite schema v6 and the server Sync API.
 */

export type FieldKind =
  | 'string'
  | 'text'
  | 'integer'
  | 'float'
  | 'currency'
  | 'boolean'
  | 'checkbox'
  | 'date'
  | 'datetime'
  | 'enum'
  | 'url'
  | 'node_link'
  | 'spreadsheet';

export interface TypeRow {
  id: number;
  parent_id: number | null;
  position: number;
  name: string;
  icon: string | null;
  color: string | null;
  builtin: number;
  child_type_id: number | null;
}

export interface TypeDefaultTagRow {
  type_id: number;
  tag: string;
}

export interface NodeRow {
  id: number;
  parent_id: number | null;
  position: number;
  type_id: number;
  name: string;
  notes: string;
  favourite?: number; // absent on older cached rows
  expanded: number;
  created_at: string;
  modified_at: string;
  deleted_at: string | null;
  deleted_batch: number | null;
  orig_parent_id: number | null;
  orig_position: number | null;
  branch_id: number | null;
}

export interface NodeTagRow {
  node_id: number;
  tag: string;
  source: 'parsed' | 'manual';
}

export interface FieldDefRow {
  id: number;
  owner_kind: 'type' | 'node';
  owner_id: number;
  name: string;
  kind: FieldKind;
  position: number;
  required: number;
  default_value: string | null;
  min_value: string | null;
  max_value: string | null;
  regex: string | null;
  enum_values: string | null; // JSON array string
  rollup: string | null;
  overrides_def_id: number | null;
  allow_cancelled: number;
}

export interface FieldValueRow {
  node_id: number;
  field_def_id: number;
  value_text: string;
  value_num: number | null;
  currency_code: string | null;
}

export interface BookmarkRow {
  id: number;
  letter: string | null;
  name: string;
  node_id: number;
  position: number;
}

export type SearchViewMode = 'list' | 'tree';

export interface SavedSearchRow {
  id: number;
  name: string;
  query: string;
  position: number;
  /** 1: pinned as a quick shortcut (schema v7; absent in rows cached from older servers) */
  pinned?: number;
  /** How a pinned chip opens this search (schema v14; absent in older cached rows = 'list') */
  view_mode?: SearchViewMode;
}

export interface VoiceReadoutRow {
  id: number;
  name: string;
  query: string;
  /** Number of words to read from each matching item (0 = all words). */
  max_words: number;
  position: number;
  /** 1: omit #tags from spoken output (schema v12; absent in older cached rows = 0) */
  skip_tags?: number;
  /** 1: pinned as a quick chip above the tree (schema v13; absent in older cached rows = 0) */
  pinned?: number;
}

export interface PlannerProfileRow {
  id: number;
  name: string;
  position: number;
}

export interface PlannerContextRow {
  id: number;
  profile_id?: number;
  name: string;
  /** JSON array of normalised tag strings */
  tags: string;
  /** Positive cost/weight for Weighted Set Cover (default 1.0) */
  cost: number;
  position: number;
  /** 1: pinned into the active plan (forced-seed Set Cover) */
  pinned: number;
}

export interface PlannerStateRow {
  key: string;
  value_json: string;
}

export interface NodeBranchRow {
  id: number;
  node_id: number;
  name: string;
  is_active: number;
  stash_node_id: number | null;
  base_snapshot_id: number | null;
  created_at: string;
  updated_at: string;
}

export interface NodeSnapshotRow {
  id: number;
  node_id: number;
  label: string;
  branch_name: string;
  node_count: number;
  created_at: string;
  payload: string;
}

export interface DbSnapshotRow {
  id: number;
  label: string;
  node_count: number;
  created_at: string;
  payload_gz: string;
}

export interface DbTables {
  type: TypeRow[];
  type_default_tag: TypeDefaultTagRow[];
  node: NodeRow[];
  node_tag: NodeTagRow[];
  field_def: FieldDefRow[];
  field_value: FieldValueRow[];
  bookmark: BookmarkRow[];
  saved_search: SavedSearchRow[];
  voice_readout: VoiceReadoutRow[];
  planner_profile: PlannerProfileRow[];
  planner_context: PlannerContextRow[];
  planner_state: PlannerStateRow[];
  node_branch: NodeBranchRow[];
  node_snapshot: NodeSnapshotRow[];
  db_snapshot: DbSnapshotRow[];
}

export type TableName = keyof DbTables;

export const TABLE_NAMES: TableName[] = [
  'type',
  'type_default_tag',
  'node',
  'node_tag',
  'field_def',
  'field_value',
  'bookmark',
  'saved_search',
  'voice_readout',
  'planner_profile',
  'planner_context',
  'planner_state',
  'node_branch',
  'node_snapshot',
  'db_snapshot',
];

/** Primary key columns of each synced table (as in SQLite `schema.py`). */
export const TABLE_PKS: Record<TableName, string[]> = {
  type: ['id'],
  type_default_tag: ['type_id', 'tag'],
  node: ['id'],
  node_tag: ['node_id', 'tag', 'source'],
  field_def: ['id'],
  field_value: ['node_id', 'field_def_id'],
  bookmark: ['id'],
  saved_search: ['id'],
  voice_readout: ['id'],
  planner_profile: ['id'],
  planner_context: ['id'],
  planner_state: ['key'],
  node_branch: ['id'],
  node_snapshot: ['id'],
  db_snapshot: ['id'],
};

export interface UndoHistoryItem {
  id: number;
  label: string;
  created_at: string;
  undone: number;
}

export interface EventLogNodeRef {
  id: number;
  name: string;
}

export interface EventLogItem {
  id: number;
  created_at: string;
  source: string;
  label: string;
  nodes: EventLogNodeRef[];
  node_count: number;
}

export interface EventLogResponse {
  ok: boolean;
  events: EventLogItem[];
  has_more: boolean;
  error?: string;
}

/** entity_key -> [ts, writer] */
export type LwwMap = Record<string, [string, string]>;

export interface SyncChange {
  seq: number;
  table: TableName;
  op: 'i' | 'u' | 'd';
  pk: Record<string, unknown>;
  row: Record<string, unknown> | null;
  client_id: string | null;
  ts: string;
}

export interface SyncFullResponse {
  full: true;
  title?: string;
  file_uuid: string;
  schema_version: number;
  readonly: boolean;
  default_currency: string;
  /** The server's clock (absent from older servers). */
  now?: string;
  seq: number;
  min_seq: number;
  generation?: number;
  tables: DbTables;
  lww: LwwMap;
  undo_history: UndoHistoryItem[];
}

export interface SyncPullDeltaResponse {
  full: false;
  title?: string;
  default_currency?: string;
  now?: string;
  file_uuid: string;
  readonly: boolean;
  seq: number;
  generation?: number;
  changes: SyncChange[];
  lww: LwwMap;
  undo_history: UndoHistoryItem[];
}

export type SyncPullResponse = SyncFullResponse | SyncPullDeltaResponse;

export interface SyncOp {
  op_id: string;
  type: string;
  ts: string;
  payload: Record<string, unknown>;
}

export type IdMap = Record<string, Record<string, number>>;

export interface SyncPushResultItem {
  op_id: string | null;
  status: 'applied' | 'lww_skipped' | 'error';
  duplicate?: boolean;
  merged?: boolean;
  steps?: number;
  error?: string;
  reason?: string;
  created?: IdMap;
  id?: number;
  ids?: number[];
  label?: string | null;
  [k: string]: unknown;
}

export interface SyncConflictEntry {
  id: string;
  at: string;
  opId: string;
  opType: string;
  reason: string;
}

export interface SyncPushResponse {
  ok: boolean;
  seq: number;
  /** Another writer changed the database after the client's base_seq. */
  stale_base?: boolean;
  id_map: IdMap;
  results: SyncPushResultItem[];
  undo_history: UndoHistoryItem[];
  error?: string;
}

export interface MountInfo {
  name: string;
  path: string;
  readonly: boolean;
  url: string;
  nodes?: number;
  file_uuid?: string;
  seq?: number;
  error?: string;
}

export interface DbMetaRecord {
  dbKey: string; // e.g. "mount:work" | "single" | "local:<id>"
  kind: 'synced' | 'local';
  mountName?: string;
  localId?: string;
  title: string;
  fileUuid: string;
  seq: number;
  readonly: boolean;
  defaultCurrency: string;
  lastSyncedAt: string | null;
  createdAt: string;
  nextTempId: number; // cached tabs start at a random negative ID and count down; local DBs count up
  /**
   * An op was rejected or LWW-skipped after it was applied optimistically, so
   * local rows may differ from the server's: the next pull must be a full one.
   * Kept (and saved) until one is applied. Absent in older records = false.
   */
  needFullPull?: boolean;
  /** Newest edit pulled from the server: later edits here are stamped after it (lww.ts observeUtc). */
  clock?: string;
}

export function emptyTables(): DbTables {
  return {
    type: [
      {
        id: 1,
        parent_id: null,
        position: 0,
        name: 'Node',
        icon: null,
        color: null,
        builtin: 1,
        child_type_id: null,
      },
    ],
    type_default_tag: [],
    node: [],
    node_tag: [],
    field_def: [],
    field_value: [],
    bookmark: [],
    saved_search: [],
    voice_readout: [],
    planner_profile: [{ id: 1, name: 'Default', position: 0 }],
    planner_context: [],
    planner_state: [],
    node_branch: [],
    node_snapshot: [],
    db_snapshot: [],
  };
}

export const ROOT_TYPE_ID = 1;
