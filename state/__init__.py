"""State store (design.md §3.3, §6.3, §18, ADR-009, ADR-014): PostgreSQL + Redis, tenant scoped.

Every table has a non-null ``tenant_id``. Isolation is enforced twice: every query filters on
``tenant_id`` (application level) and PostgreSQL row-level security restricts the application role
to the tenant bound to the current transaction (database level). Both must be bypassed to leak.
"""
