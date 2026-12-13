/**
 * RBAC 权限辅助 Hook（frontend.md §5）。
 */

import { useMe } from "../api/queries";
import type { Role } from "../api/types";

const ROLE_RANK: Record<Role, number> = {
  researcher: 0,
  approver: 1,
  admin: 2,
};

export function hasMinRole(role: Role | null | undefined, min: Role): boolean {
  if (!role) return false;
  return ROLE_RANK[role] >= ROLE_RANK[min];
}

export function useCan(): (min: Role) => boolean {
  const { data: me } = useMe();
  return (min: Role) => hasMinRole(me?.role, min);
}
