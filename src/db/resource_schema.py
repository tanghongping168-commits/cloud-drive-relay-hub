"""Explicit resource tenancy migration, preserving row IDs and custom metadata."""
import re


def ensure_request_ownership(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(resource_requests)")}
    if not columns:
        return
    for name, definition in (
        ("tenant_id", "TEXT NOT NULL DEFAULT 'MAIN'"),
        ("visitor_ref", "TEXT"),
        ("request_key", "TEXT"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE resource_requests ADD COLUMN {name} {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_resource_requests_owner_id ON resource_requests(tenant_id,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_resource_requests_owner_status ON resource_requests(tenant_id,status,created_at,id)")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_resource_requests_replay
        ON resource_requests(tenant_id,visitor_ref,request_key) WHERE request_key IS NOT NULL""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS resource_requests_owner_immutable
        BEFORE UPDATE OF tenant_id ON resource_requests WHEN NEW.tenant_id<>OLD.tenant_id
        BEGIN SELECT RAISE(ABORT,'request owner is immutable'); END""")


def add_resource_ownership_columns(conn):
    for table, fields in {
        "resources": {"tenant_id": "TEXT NOT NULL DEFAULT 'MAIN'", "source_key": "TEXT DEFAULT NULL",
                      "credential_generation": "INTEGER DEFAULT NULL"},
        "temp_share": {"tenant_id": "TEXT NOT NULL DEFAULT 'MAIN'", "credential_generation": "INTEGER DEFAULT NULL"},
    }.items():
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not columns:
            continue
        for name, definition in fields.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _replace_global_resource_uniques(conn):
    indexes = list(conn.execute("PRAGMA index_list(resources)"))
    global_indexes = {}
    for index in indexes:
        name = index[1]
        quoted = '"' + name.replace('"', '""') + '"'
        fields = [r[2] for r in conn.execute(f"PRAGMA index_info({quoted})")]
        if index[2] and fields in (["share_link"], ["file_id"]):
            global_indexes[name] = (fields[0], index[3])
    if not global_indexes:
        return
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        quoted = '"' + table.replace('"', '""') + '"'
        if any(r[2] == "resources" for r in conn.execute(f"PRAGMA foreign_key_list({quoted})")):
            raise RuntimeError("Custom resource foreign keys require an explicit migration review")
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='resources'").fetchone()[0]
    for field, origin in global_indexes.values():
        if origin == "u":
            pattern = rf'(\b{field}\b\s+TEXT(?:\s+NOT\s+NULL)?(?:\s+DEFAULT\s+NULL)?)\s+UNIQUE\b'
            sql, count = re.subn(pattern, r'\1', sql, flags=re.I)
            if count != 1:
                raise RuntimeError("Unrecognized global resource constraint; migration stopped without data changes")
    sql, count = re.subn(r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?["`\[]?resources["`\]]?',
                         'CREATE TABLE resources_tenant_migration', sql, count=1, flags=re.I)
    if count != 1:
        raise RuntimeError("Unrecognized resource table definition")
    definitions = [r[1] for r in conn.execute("SELECT name,sql FROM sqlite_master WHERE tbl_name='resources' AND type IN ('index','trigger') AND sql IS NOT NULL")
                   if r[0] not in global_indexes and r[0] != "idx_resources_owner_file"]
    columns = ','.join('"' + r[1].replace('"', '""') + '"' for r in conn.execute("PRAGMA table_info(resources)"))
    sequence = (conn.execute("SELECT seq FROM sqlite_sequence WHERE name='resources'").fetchone()
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else None)
    conn.execute(sql)
    conn.execute(f"INSERT INTO resources_tenant_migration ({columns}) SELECT {columns} FROM resources")
    conn.execute("DROP TABLE resources")
    conn.execute("ALTER TABLE resources_tenant_migration RENAME TO resources")
    for definition in definitions:
        conn.execute(definition)
    if sequence:
        conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='resources'", sequence)


def migrate_resource_ownership(conn):
    if not conn.in_transaction:
        raise RuntimeError("Resource migration requires a caller-owned transaction")
    add_resource_ownership_columns(conn)
    resources = bool(conn.execute("PRAGMA table_info(resources)").fetchone())
    shares = bool(conn.execute("PRAGMA table_info(temp_share)").fetchone())
    if (resources or shares) and not conn.execute("PRAGMA table_info(cloud_accounts)").fetchone():
        raise RuntimeError("Base account schema must be upgraded before enabling distribution")
    if conn.execute("PRAGMA table_info(resources)").fetchone():
        _replace_global_resource_uniques(conn)
        conn.execute("DROP INDEX IF EXISTS idx_resources_owner_file")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_tenant_share ON resources(tenant_id,share_link)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_tenant_file ON resources(tenant_id,cloud_name,COALESCE(account_id,-1),file_id) WHERE file_id IS NOT NULL AND file_id!=''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resources_tenant_source ON resources(tenant_id,source_key,account_id,credential_generation)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cleanup_resources_account ON resources(account_id,id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resources_owner_id ON resources(tenant_id,id)")
    for table in ("resources", "temp_share"):
        if not conn.execute(f"PRAGMA table_info({table})").fetchone():
            continue
        for event in ("INSERT", "UPDATE"):
            # Existing dangling MAIN references remain compatible. Agent writes
            # always require an account of the same owner, cloud and generation.
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_tenant_{event.lower()}
                BEFORE {event} ON {table} WHEN (
                    NEW.account_id IS NOT NULL AND EXISTS(SELECT 1 FROM cloud_accounts a WHERE a.id=NEW.account_id AND a.tenant_id<>NEW.tenant_id)
                ) OR (NEW.tenant_id<>'MAIN' AND NOT EXISTS(
                    SELECT 1 FROM cloud_accounts a WHERE a.id=NEW.account_id AND a.tenant_id=NEW.tenant_id
                    AND a.cloud_name=NEW.cloud_name AND NEW.credential_generation IS NOT NULL AND NEW.credential_generation>0
                )) BEGIN SELECT RAISE(ABORT,'resource account owner mismatch'); END""")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_owner_immutable BEFORE UPDATE OF tenant_id ON {table}
            WHEN NEW.tenant_id<>OLD.tenant_id BEGIN SELECT RAISE(ABORT,'resource owner is immutable'); END""")
    if conn.execute("PRAGMA table_info(temp_share)").fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_temp_share_tenant ON temp_share(tenant_id,cloud_name,original_key,account_id,credential_generation,status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cleanup_temp_account_file ON temp_share(account_id,file_id,status)")
