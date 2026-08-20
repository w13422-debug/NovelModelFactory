CREATE TABLE app_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

INSERT INTO app_metadata(key, value) VALUES
    ('product', 'Novel Agent Model Factory'),
    ('capability', 'book_atom_extraction'),
    ('language', 'zh-CN');
