"""Additive account ownership migration shared by both explicit initializers."""


def migrate_account_ownership(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(cloud_accounts)")}
    if not columns:
        return
    definitions = {
        "tenant_id": "TEXT NOT NULL DEFAULT 'MAIN'",
        "credential_generation": "INTEGER NOT NULL DEFAULT 1",
        "credential_key_version": "TEXT DEFAULT NULL",
        "provider_subject": "TEXT DEFAULT NULL",
    }
    for name, definition in definitions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE cloud_accounts ADD COLUMN {name} {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_accounts_tenant ON cloud_accounts(tenant_id,cloud_name,is_active,is_valid)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_provider_subject ON cloud_accounts(cloud_name,provider_subject) WHERE provider_subject IS NOT NULL AND provider_subject!=''")
