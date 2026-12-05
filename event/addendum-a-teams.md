# Addendum A: Teams

Dec 5, 2026 · @Pierre

Organizations can now be split into nested teams, and permissions inherit down the tree. This addendum is part of the scored spec, and everything in the original spec still applies unless this addendum changes it.

## New endpoints

| Method and path | Who | Body | Success |
| --- | --- | --- | --- |
| `POST /api/orgs/{orgId}/teams` | See "Managing teams" | `name`, `parent_team_id` (optional) | `201 {team}` |
| `GET /api/orgs/{orgId}/teams` | Any org member | (none) | `200` paginated list of teams, each with `id`, `name` and `parent_team_id` |
| `PATCH /api/orgs/{orgId}/teams/{teamId}` | Org owner | `name`, `parent_team_id` (either, or both) | `200 {team}` |
| `DELETE /api/orgs/{orgId}/teams/{teamId}` | Org owner | (none) | `204` |
| `GET /api/orgs/{orgId}/teams/{teamId}/members` | Any org member | (none) | `200` paginated list of `{user, role}` |
| `POST /api/orgs/{orgId}/teams/{teamId}/members` | See "Managing teams" | `user_id`, `role` (`lead` or `member`) | `201 {team_id, user, role}` |
| `DELETE /api/orgs/{orgId}/teams/{teamId}/members/{userId}` | See "Managing teams" | (none) | `204` |

Events gain an optional `team_id`, settable on create and update, and returned on every event object. A null `team_id` means the event belongs to no team.

## Words used below

- A team's **subtree** is the team itself plus all of its descendants.
- A user **covers** an event if the event has no team, or if its team is in the subtree of any team the user belongs to.
- A user **leads** an event if its team is in the subtree of a team where they are `lead`. Nobody leads an event that has no team.

## Permission rules

1. A user must already be an org member to join a team. Otherwise 404.
2. Org owners keep full access to everything, as before. Owners can also belong to teams, which changes nothing for them.
3. Org staff who belong to **no** team keep their current access to every event in the org.
4. Org staff who belong to **at least one** team can only see and manage events they cover.
5. A team `lead` can additionally issue refunds, view the ledger and manage webhooks, but only for events they lead (see "Leads" below).
6. A team `member` has the same event access as org staff, limited by rule 4.
7. Access never flows up or sideways. A member of `Toronto > Music` cannot see events owned by `Toronto` or `Toronto > Sports`.
8. Events a staff member can't see are 404 for them, not 403, on every route that takes an event or something inside it (orders, tickets, check-in, attendees, CSV, covers). Event lists, attendee lists, order lists, the ledger and CSV exports are all filtered by the same rule.
9. Public routes, and buyers' access to their own orders and tickets, are not affected by teams.

## Managing teams

- Only org owners can create root teams (no `parent_team_id`). The lead of a team, or of any of its ancestors, can create child teams under it.
- Org owners can add and remove team members anywhere. A lead can add and remove members and leads in any team in their subtree, with one limit: a lead can only add users who are already in a team of that subtree. Only an org owner can add a user to their first team, or remove a user from their last team. A lead who tries either gets 403. This applies to leads removing themselves too.
- A user can belong to several teams, with one role in each. Adding someone already in that team returns 409 `already_member`, whatever the role. Removing someone who isn't in it returns 404.
- Removing a user from the org removes them from all its teams. Deleting a team removes its memberships.
- When a staff member leaves their last team, rule 3 applies again and they can see every event in the org. This is intended, which is why only an org owner can make it happen. Removing a user from the org doesn't count, since they lose all access anyway.
- Staff without the right to manage a team get 403. Teams of other orgs are 404.

## Events and teams

- `team_id` must be a team of the same org, otherwise 404.
- On create, staff in teams can set `team_id` to no team or to any team whose events they would cover. Staff in no team can set any team of the org.
- Changing an existing event's `team_id` needs one of these:
  - the org owner role, or
  - leading the event's current team **and** the new team. Leads can't move an event to no team.
  Anyone else gets 403 if they can see the event.

## Leads

- A lead can refund orders for events they lead, using the existing refunds route.
- A lead can view the ledger. It only contains entries for events they lead, and `summary` covers the same entries.
- A lead can create, list and delete webhooks, using the existing webhook routes. A lead's webhook belongs to that lead: it only receives events for events the lead leads when the event fires, and the lead only sees and deletes their own webhooks. Webhooks created by an org owner receive everything, as before.
- A lead whose team membership is removed keeps their webhooks, which receive nothing until they lead events again.

## Constraints

- A root team is level 1. Teams nest up to 5 levels deep. Creating or moving a team so that any team would be deeper returns 400 `team_too_deep`.
- Setting a parent that is the team itself or one of its descendants returns 400 `team_cycle`.
- Deleting a team with child teams or events returns 409 `team_not_empty`.

## New error codes

| Status | Codes |
| --- | --- |
| 400 | `team_too_deep`, `team_cycle` |
| 409 | `team_not_empty`, `already_member` |
