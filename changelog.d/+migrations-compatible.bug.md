The previous version keeps running on the migrated database during a deployment and after a rollback: a column it reads is dropped one release later, and one it does not write has a default
