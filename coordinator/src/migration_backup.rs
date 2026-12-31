//! Backup before a schema migration, and refusal of a database from a newer coordinator (PRD-003).
use crate::config::Config;
use rusqlite::{types::ValueRef, Connection, OpenFlags};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// `PRAGMA user_version` read through a read-only connection, without migration or pragma writes.
/// Returns `None` when the file does not exist or cannot be read as SQLite.
pub fn stored_version(db_file: &Path) -> Option<i64> {
    let c = Connection::open_with_flags(db_file, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX).ok()?;
    c.busy_timeout(Duration::from_secs(5)).ok()?;
    c.query_row("PRAGMA user_version", [], |r| r.get(0)).ok()
}

/// Newest regular, non-symlink `coordinator-*.sqlite3` or `pre-migration-v*.sqlite3` by modification time.
pub fn newest_backup(backup_dir: &Path) -> Option<PathBuf> {
    std::fs::read_dir(backup_dir)
        .ok()?
        .filter_map(Result::ok)
        .filter_map(|entry| {
            let name = entry.file_name();
            let name = name.to_str()?;
            if !name.ends_with(".sqlite3") || !(name.starts_with("coordinator-") || name.starts_with("pre-migration-v")) {
                return None;
            }
            let meta = std::fs::symlink_metadata(entry.path()).ok()?;
            if !meta.is_file() {
                return None;
            }
            Some((meta.modified().ok()?, entry.path()))
        })
        .max_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)))
        .map(|(_, path)| path)
}

/// Refuse a database written by a newer coordinator, with recovery instructions and the newest backup.
pub fn check_not_newer(data_dir: &Path, cfg: &Config, db_file: &Path) -> Result<(), String> {
    let Some(version) = stored_version(db_file).filter(|v| *v > crate::db::SCHEMA_VERSION) else {
        return Ok(());
    };
    let backup_dir = cfg.backup_directory(data_dir);
    let backup = match newest_backup(&backup_dir) {
        Some(path) => format!("newest backup: {}", path.display()),
        None => format!("no backup was found in {}", backup_dir.display()),
    };
    Err(format!(
        "database schema version {version} is newer than this binary supports ({}); \
         install a coordinator that supports it, or restore a backup made by this version with \
         `bridge-coordinator restore --data-dir {} --input <backup>`; {backup}",
        crate::db::SCHEMA_VERSION,
        data_dir.display()
    ))
}

/// [`crate::db::Db::open`] for command-line tools: the same refusal of a newer database and backup before a
/// migration as `serve`.
pub fn open_migrating(data_dir: &Path) -> Result<crate::db::Db, String> {
    let db_file = crate::db_path(data_dir);
    // The configuration is only needed to back up or to refuse: a key this binary does not know must not stop
    // a command on a current database.
    if stored_version(&db_file).is_some_and(|version| version != 0 && version != crate::db::SCHEMA_VERSION) {
        let cfg = Config::load(data_dir)?;
        check_not_newer(data_dir, &cfg, &db_file)?;
        backup_before_migration(data_dir, &cfg, &db_file, crate::now())?;
    }
    crate::db::Db::open(&db_file).map_err(|e| format!("cannot open database: {e}"))
}

/// A digest of the schema and every row. None when the file cannot be read completely.
fn content_digest(path: &Path) -> Option<Vec<u8>> {
    let c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX).ok()?;
    let mut hash = ring::digest::Context::new(&ring::digest::SHA256);
    let mut feed = |kind: u8, bytes: &[u8]| {
        hash.update(&[kind]);
        hash.update(&(bytes.len() as u64).to_le_bytes());
        hash.update(bytes);
    };
    let tables: Vec<(String, String, String)> = c
        .prepare("SELECT type, name, COALESCE(sql,'') FROM sqlite_schema ORDER BY type, name")
        .ok()?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
        .ok()?
        .collect::<Result<_, _>>()
        .ok()?;
    for (kind, name, sql) in tables {
        feed(b's', sql.as_bytes());
        if kind != "table" {
            continue;
        }
        let mut statement = c.prepare(&format!("SELECT * FROM \"{}\"", name.replace('"', "\"\""))).ok()?;
        let columns = statement.column_count();
        let mut rows = statement.query([]).ok()?;
        while let Some(row) = rows.next().ok()? {
            for index in 0..columns {
                match row.get_ref(index).ok()? {
                    ValueRef::Null => feed(b'n', &[]),
                    ValueRef::Integer(v) => feed(b'i', &v.to_le_bytes()),
                    ValueRef::Real(v) => feed(b'r', &v.to_le_bytes()),
                    ValueRef::Text(v) => feed(b't', v),
                    ValueRef::Blob(v) => feed(b'b', v),
                }
            }
        }
    }
    Some(hash.finish().as_ref().to_vec())
}

/// After `new` was written: keep an older backup with the same content in its place, else bound the number of
/// backups of this migration. The oldest one, taken before the first attempt, is never removed.
fn settle_backups(dir: &Path, new: PathBuf, from: i64, to: i64, keep: usize) -> PathBuf {
    let prefix = format!("pre-migration-v{from}-to-v{to}-");
    let Ok(entries) = std::fs::read_dir(dir) else {
        return new;
    };
    let mut others: Vec<(std::time::SystemTime, PathBuf)> = entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| {
            *path != new
                && path
                    .file_name()
                    .and_then(|name| name.to_str())
                    .is_some_and(|name| name.starts_with(&prefix) && name.ends_with(".sqlite3"))
        })
        .filter_map(|path| {
            let meta = std::fs::symlink_metadata(&path).ok().filter(|m| m.is_file())?;
            Some((meta.modified().ok()?, path))
        })
        .collect();
    others.sort();
    if let Some(digest) = content_digest(&new) {
        let same = others
            .iter()
            .find(|(_, path)| crate::ops::integrity_ok_cancellable(path, None) == Ok(from) && content_digest(path).as_ref() == Some(&digest));
        if let Some((_, existing)) = same {
            if std::fs::remove_file(&new).is_ok() {
                return existing.clone();
            }
        }
    }
    let surplus = (others.len() + 1).saturating_sub(keep.max(2));
    for (_, path) in others.iter().skip(1).take(surplus) {
        let _ = std::fs::remove_file(path);
    }
    new
}

/// Back up an existing nonzero older schema before migration. A backup whose content matches an
/// earlier one is not kept twice.
/// `db_file` must be `crate::db_path(data_dir)`, the source used by `ops::backup_with`.
pub fn backup_before_migration(data_dir: &Path, cfg: &Config, db_file: &Path, now: i64) -> Result<Option<PathBuf>, String> {
    let Some(from) = stored_version(db_file).filter(|v| 0 < *v && *v < crate::db::SCHEMA_VERSION) else {
        return Ok(None);
    };
    let to = crate::db::SCHEMA_VERSION;
    let result = (|| {
        let dir = cfg.backup_directory(data_dir);
        crate::backups::ensure_dir(&dir)?;
        let stem = format!("pre-migration-v{from}-to-v{to}-{}", crate::utc_stamp_at(now));
        let mut target = dir.join(format!("{stem}.sqlite3"));
        let mut sequence = 1;
        while target.try_exists().map_err(|e| e.to_string())? || std::fs::symlink_metadata(&target).is_ok() {
            target = dir.join(format!("{stem}-{sequence}.sqlite3"));
            sequence += 1;
        }
        crate::ops::backup_with(
            data_dir,
            &target,
            &crate::ops::BackupOptions {
                force: true,
                ..Default::default()
            },
        )?;
        Ok::<_, String>(target)
    })();
    let target = result.map_err(|e| format!("cannot back up the database before migrating it: {e}"))?;
    let target = settle_backups(&cfg.backup_directory(data_dir), target, from, to, cfg.backup_keep as usize);
    eprintln!(
        "bridge-coordinator: database schema {from} will be migrated to {to}; backup written to {}",
        target.display()
    );
    Ok(Some(target))
}
