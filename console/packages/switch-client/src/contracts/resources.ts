/** The workspace's library: reference types, references, documents and packages, as their routes answer for them. */

export interface ReferenceTypeInfo {
  type: string;
  display_name: string;
  instructions: string;
  value_schema: Record<string, unknown>;
  value_hint: string;
  is_builtin: boolean;
  // Null for a built-in. A user-defined type names its author wherever it is
  // offered: its instructions are prose every agent in the room is told to follow.
  owner_id: string | null;
  owner_name: string | null;
}

export interface ReferenceTypeDetail {
  type: string;
  display_name: string;
  instructions: string;
  value_schema: Record<string, unknown>;
  value_hint: string;
  is_builtin: boolean;
  owner_id: string;
  owner_name: string | null;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  shadowed_by_builtin: boolean;
  created_at: string;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
}

export interface ReferenceTypeCreateInput {
  type: string;
  display_name: string;
  instructions: string;
  value_hint: string;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
}

export interface ReferenceTypeUpdateInput {
  display_name?: string;
  instructions?: string;
  value_hint?: string;
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
}

export interface ReferenceTypeDeleteResult {
  deleted_type: string;
}

export interface ReferenceDetail {
  id: string;
  owner_id: string;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  type: string;
  name: string;
  description: string;
  instructions: string;
  value: Record<string, unknown>;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  packages: string[];
  created_at: string;
  // Resolved server-side and unfiltered by the type's visibility. Null when
  // the slug resolves to no type at all.
  type_display_name: string | null;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
  // Whether what is in it came with it, and so whether its page opens for
  // the viewer. Always true here: only a package's list withholds anything
  // (`PackageReference`).
  can_read: boolean;
}

/** A reference as a package lists it. Someone else's private item in a
 * package, which its owner cannot share, comes with `can_read` false and
 * what is in it null. */
export type PackageReference = Omit<ReferenceDetail, 'instructions' | 'value'> & {
  instructions: string | null;
  value: Record<string, unknown> | null;
};

export interface ReferenceCreateInput {
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  type: string;
  name: string;
  description: string;
  instructions: string;
  value: Record<string, unknown>;
}

export interface ReferenceUpdateInput {
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
  name?: string;
  description?: string;
  instructions?: string;
  value?: Record<string, unknown>;
}

export interface DocumentSummary {
  id: string;
  owner_id: string | null;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  name: string;
  description: string;
  instructions: string;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  packages: string[];
  scope: 'global' | 'room';
  room_id: string | null;
  created_by_agent_id: string | null;
  created_by_agent_name: string | null;
  created_at: string;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
  // Handing it to someone else: never for a document scoped to one room.
  can_transfer: boolean;
  // As on `ReferenceDetail`.
  can_read: boolean;
}

export interface DocumentDetail extends DocumentSummary {
  content: string;
}

/** A document as a package lists it, withheld as `PackageReference` is. */
export type PackageDocument = Omit<DocumentSummary, 'instructions'> & {
  instructions: string | null;
};

export interface DocumentCreateInput {
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  name: string;
  description: string;
  instructions: string;
  content: string;
}

export interface DocumentUpdateInput {
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
  name?: string;
  description?: string;
  instructions?: string;
  content?: string;
}

export interface ResourceRoom {
  room_id: string;
  room_name: string;
  // Whether the viewer may unlink the resource from this room: they take part
  // in it, or are a room admin or the platform operator.
  can_unlink: boolean;
}

export interface ResourceDeleteResult {
  deleted_id: string;
  detached_room_ids: string[];
  affected_package_ids?: string[];
}

export interface PackageDetail {
  id: string;
  owner_id: string;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  name: string;
  description: string;
  instructions: string;
  references_count: number;
  documents_count: number;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  created_at: string;
  // Whether the caller may open the package. Only a room's package list
  // includes packages the caller cannot read.
  can_read: boolean;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
}

export interface PackageCreateInput {
  read_visibility: 'public' | 'private';
  write_visibility: 'public' | 'private';
  name: string;
  description: string;
  instructions: string;
}

export interface PackageUpdateInput {
  read_visibility?: 'public' | 'private';
  write_visibility?: 'public' | 'private';
  name?: string;
  description?: string;
  instructions?: string;
}

export interface PackageMemberRemoveResult {
  package_id: string;
  member_id: string;
  // The rooms that lost sight of the member, of those the viewer may read.
  affected_room_ids: string[];
  affected_room_names: string[];
  // How many more did among rooms the viewer may not read, never named.
  hidden_affected_rooms_count: number;
}
