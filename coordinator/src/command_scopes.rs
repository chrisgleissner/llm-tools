//! Required API token scope for each registered worker command.
//!
//! Keep this table aligned with Python's `bridge_commands.OPERATIONS` and the
//! corresponding resource routes. Unknown operations have no scope and must be refused.

use crate::scopes::{ADMIN, OPERATE, READ};

pub const TABLE: &[(&str, &str)] = &[
    ("mission.activity_line", READ),
    ("mission.agents", READ),
    ("mission.cancel", OPERATE),
    ("mission.continue", OPERATE),
    ("mission.create", OPERATE),
    ("mission.delete", OPERATE),
    ("mission.events", READ),
    ("mission.finish", OPERATE),
    ("mission.list", READ),
    ("mission.pause", OPERATE),
    ("mission.resume", OPERATE),
    ("mission.rotation.get", READ),
    ("mission.rotation.put", OPERATE),
    ("mission.settings.get", READ),
    ("mission.settings.patch", OPERATE),
    ("mission.start", OPERATE),
    ("mission.station", READ),
    ("mission.status", READ),
    ("mission.steer", OPERATE),
    ("mission.stop", OPERATE),
    ("mission.suspend_until_credits", ADMIN),
    ("proposal.accept", OPERATE),
    ("proposal.create", OPERATE),
    ("proposal.decide", OPERATE),
    ("proposal.list", READ),
    ("proposal.reject", OPERATE),
    ("session.list", READ),
    ("task.add", OPERATE),
    ("task.amend", OPERATE),
    ("task.cancel", OPERATE),
    ("task.dependency", OPERATE),
    ("task.diff", READ),
    ("task.list", READ),
    ("task.output", READ),
    ("task.pause", OPERATE),
    ("task.priority", OPERATE),
    ("task.reject", OPERATE),
    ("task.reorder", OPERATE),
    ("task.resume", OPERATE),
    ("task.retry", OPERATE),
    ("task.show", READ),
    ("task.verify", OPERATE),
    ("usage.snapshot", READ),
    ("worker.audit", ADMIN),
    ("worker.doctor", READ),
    ("worker.gc", OPERATE),
    ("worker.restore", ADMIN),
];

/// Return the required scope, or `None` for an unregistered operation.
pub fn required_scope(operation: &str) -> Option<&'static str> {
    TABLE.iter().find_map(|&(name, scope)| (name == operation).then_some(scope))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_operations_require_their_resource_scope() {
        for operation in ["mission.list", "task.output", "worker.doctor", "mission.settings.get"] {
            assert_eq!(required_scope(operation), Some(READ), "{operation}");
        }
        for operation in ["mission.create", "task.add", "mission.settings.patch", "worker.gc"] {
            assert_eq!(required_scope(operation), Some(OPERATE), "{operation}");
        }
        for operation in ["worker.audit", "worker.restore", "mission.suspend_until_credits"] {
            assert_eq!(required_scope(operation), Some(ADMIN), "{operation}");
        }
    }

    #[test]
    fn unknown_operations_fail_closed() {
        for operation in ["unknown.operation", "", "Mission.list", "mission.list "] {
            assert_eq!(required_scope(operation), None, "{operation}");
        }
    }

    #[test]
    fn every_table_entry_resolves_to_its_scope() {
        for &(operation, scope) in TABLE {
            assert!(matches!(scope, READ | OPERATE | ADMIN));
            assert_eq!(required_scope(operation), Some(scope));
        }
    }
}
