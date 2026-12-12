-- Schema of a catalogue written by Iris before the item table was renamed
-- from memes to media (taken from a synthetic test library; no rows).
CREATE TABLE memes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            arquivo TEXT,
            caminho TEXT,
            relative_path TEXT,
            storage_path TEXT,
            source_path TEXT,
            library_id INTEGER,
            imported_at TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            file_mtime REAL DEFAULT 0,
            texto_extraido TEXT DEFAULT '',
            descricao_ia TEXT DEFAULT '',
            tags TEXT DEFAULT '',
            content_hash TEXT,
            ocr_normalized TEXT DEFAULT '',
            visual_json TEXT DEFAULT '',
            objects TEXT DEFAULT '',
            style TEXT DEFAULT '',
            source_work TEXT DEFAULT '',
            humor TEXT DEFAULT '',
            context TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            model_name TEXT DEFAULT '',
            embedding_dim INTEGER DEFAULT 0,
            schema_version INTEGER DEFAULT 0,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            audio_fingerprint TEXT DEFAULT NULL,
            perceptual_hash TEXT DEFAULT NULL,
            metadata_json TEXT DEFAULT '',
            thumb_hash TEXT DEFAULT '',
            changed_seq INTEGER NOT NULL DEFAULT 0,
            file_ext TEXT GENERATED ALWAYS AS (CASE WHEN instr(arquivo, '.') = 0 THEN '' ELSE '.' || lower(substr(arquivo, length(rtrim(arquivo, replace(arquivo, '.', ''))) + 1)) END) VIRTUAL,
            FOREIGN KEY (library_id) REFERENCES media_libraries(id) ON DELETE SET NULL
        );
CREATE TABLE collections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        , cover_meme_id INTEGER DEFAULT NULL);
CREATE TABLE media_collections (
            meme_id INTEGER NOT NULL,
            collection_id INTEGER NOT NULL,
            added_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (meme_id, collection_id),
            FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE,
            FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
        );
CREATE TABLE media_libraries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            root_path TEXT,
            created_at TEXT
        );
CREATE TABLE concepts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'outro',
            search_terms TEXT NOT NULL DEFAULT '',
            auto_threshold REAL NOT NULL DEFAULT 0.65,
            created_at TEXT NOT NULL
        );
CREATE TABLE concept_references (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            concept_id INTEGER NOT NULL,
            embedding BLOB NOT NULL,
            thumbnail BLOB,
            label TEXT NOT NULL DEFAULT '',
            added_at TEXT NOT NULL,
            FOREIGN KEY (concept_id) REFERENCES concepts(id) ON DELETE CASCADE
        );
CREATE TABLE concept_media (
            concept_id INTEGER NOT NULL,
            meme_id INTEGER NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 1,
            added_at TEXT NOT NULL,
            PRIMARY KEY (concept_id, meme_id),
            FOREIGN KEY (concept_id) REFERENCES concepts(id) ON DELETE CASCADE,
            FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
        );
CREATE INDEX idx_concept_media_meme_id ON concept_media(meme_id);
CREATE TABLE persons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            cover_face_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        , embedding_sum BLOB);
CREATE TABLE faces (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meme_id INTEGER NOT NULL,
            person_id INTEGER,
            bbox TEXT NOT NULL DEFAULT '',
            det_score REAL NOT NULL DEFAULT 0,
            frame_time REAL,
            embedding BLOB NOT NULL,
            thumbnail BLOB,
            created_at TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE,
            FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE SET NULL
        );
CREATE INDEX idx_faces_meme ON faces(meme_id);
CREATE INDEX idx_faces_person_media ON faces(person_id, meme_id);
CREATE TABLE face_rejections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            person_id INTEGER,
            face_id INTEGER,
            embedding BLOB NOT NULL,
            person_embedding BLOB,
            created_at TEXT NOT NULL
        );
CREATE INDEX idx_face_rejections_person ON face_rejections(person_id);
CREATE TABLE person_media (
            person_id INTEGER NOT NULL,
            meme_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (person_id, meme_id),
            FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE CASCADE,
            FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
        );
CREATE INDEX idx_person_media_meme ON person_media(meme_id);
CREATE TRIGGER faces_person_sum_insert AFTER INSERT ON faces
        WHEN NEW.person_id IS NOT NULL
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id = NEW.person_id;
        END;
CREATE TRIGGER faces_person_sum_delete AFTER DELETE ON faces
        WHEN OLD.person_id IS NOT NULL
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id = OLD.person_id;
        END;
CREATE TRIGGER faces_person_sum_update AFTER UPDATE OF person_id, embedding ON faces
        WHEN OLD.person_id IS NOT NEW.person_id OR OLD.embedding IS NOT NEW.embedding
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id IN (OLD.person_id, NEW.person_id);
        END;
CREATE TABLE web_enrichment_jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            total INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT
        );
CREATE TABLE web_enrichment_suggestions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            meme_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            provider TEXT NOT NULL DEFAULT '',
            character TEXT NOT NULL DEFAULT '',
            source_work TEXT NOT NULL DEFAULT '',
            style TEXT NOT NULL DEFAULT '',
            meme_archetype TEXT NOT NULL DEFAULT '',
            context TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0,
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
        );
CREATE TABLE web_enrichment_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            suggestion_id INTEGER NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            domain TEXT NOT NULL DEFAULT '',
            match_type TEXT NOT NULL DEFAULT '',
            score REAL NOT NULL DEFAULT 0,
            FOREIGN KEY (suggestion_id) REFERENCES web_enrichment_suggestions(id)
                ON DELETE CASCADE
        );
CREATE INDEX idx_web_enrichment_suggestions_status ON web_enrichment_suggestions(status);
CREATE INDEX idx_web_enrichment_suggestions_meme ON web_enrichment_suggestions(meme_id);
CREATE INDEX idx_web_enrichment_sources_suggestion ON web_enrichment_sources(suggestion_id);
CREATE TABLE import_jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '[]',
            settings TEXT NOT NULL DEFAULT '{}',
            total INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            imported INTEGER NOT NULL DEFAULT 0,
            quarantined INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            finished_at TEXT
        );
CREATE TABLE import_review (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT,
            candidate_path TEXT NOT NULL,
            candidate_hash TEXT,
            candidate_phash TEXT,
            candidate_thumb BLOB,
            detection TEXT NOT NULL,
            match_meme_id INTEGER,
            match_deleted_id INTEGER,
            score REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            resolution TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            resolved_at TEXT
        );
CREATE UNIQUE INDEX idx_import_review_path ON import_review(candidate_path);
CREATE INDEX idx_import_review_status ON import_review(status);
CREATE TABLE import_ledger (
            path TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            mtime INTEGER NOT NULL DEFAULT 0,
            content_hash TEXT,
            outcome TEXT NOT NULL DEFAULT '',
            detection TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );
CREATE INDEX idx_import_ledger_hash ON import_ledger(content_hash);
CREATE TABLE media_vectors (
            media_id INTEGER PRIMARY KEY REFERENCES memes(id) ON DELETE CASCADE,
            embedding BLOB,
            desc_embedding BLOB,
            audio_embedding BLOB
        );
CREATE INDEX idx_media_vectors_audio ON media_vectors(media_id) WHERE audio_embedding IS NOT NULL;
CREATE TRIGGER memes_drop_vectors AFTER DELETE ON memes BEGIN DELETE FROM media_vectors WHERE media_id = OLD.id; END;
CREATE INDEX idx_memes_content_hash ON memes(content_hash);
CREATE INDEX idx_memes_library_id ON memes(library_id);
CREATE INDEX idx_memes_caminho ON memes(caminho);
CREATE INDEX idx_memes_relative_path ON memes(relative_path);
CREATE INDEX idx_memes_storage_path ON memes(storage_path);
CREATE INDEX idx_memes_mtime_id ON memes(file_mtime, id);
CREATE INDEX idx_memes_size_id ON memes(file_size, id);
CREATE INDEX idx_memes_name_id ON memes(arquivo COLLATE NOCASE, id);
CREATE INDEX idx_memes_ext_id ON memes(file_ext, id);
CREATE INDEX idx_memes_loaded ON memes(id, changed_seq, arquivo, file_size, file_mtime, library_id, ((instr(coalesce(descricao_ia, ''), 'Visual:') > 0 AND length(trim(substr(descricao_ia, instr(descricao_ia, 'Visual:') + 7))) > 3 AND trim(substr(descricao_ia, instr(descricao_ia, 'Visual:') + 7)) NOT LIKE 'N/A%') OR length(trim(coalesce(texto_extraido, ''))) >= 10));
CREATE INDEX idx_memes_source_path ON memes(source_path) WHERE COALESCE(source_path, '') != '';
CREATE INDEX idx_memes_cold ON memes(id, caminho, relative_path, storage_path, source_path, content_hash, perceptual_hash, thumb_hash);
CREATE INDEX idx_memes_audio_fingerprint ON memes(id) WHERE COALESCE(audio_fingerprint, '') != '';
CREATE INDEX idx_memes_model_name ON memes(model_name);
CREATE INDEX idx_memes_location ON memes((CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.location_label') END));
CREATE INDEX idx_media_collections_collection_id ON media_collections(collection_id);
CREATE INDEX idx_media_collections_members ON media_collections(collection_id, meme_id);
CREATE INDEX idx_concept_references_concept_id ON concept_references(concept_id);
CREATE TABLE catalog_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE catalog_removed (seq INTEGER PRIMARY KEY, media_id INTEGER NOT NULL);
CREATE INDEX idx_memes_changed_seq ON memes(changed_seq);
CREATE TRIGGER memes_seq_insert AFTER INSERT ON memes BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';UPDATE memes SET changed_seq = (SELECT value FROM catalog_state WHERE key = 'seq') WHERE id = NEW.id; END;
CREATE TRIGGER memes_seq_update AFTER UPDATE ON memes WHEN NEW.changed_seq IS OLD.changed_seq BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';UPDATE memes SET changed_seq = (SELECT value FROM catalog_state WHERE key = 'seq') WHERE id = NEW.id; END;
CREATE TRIGGER memes_seq_delete AFTER DELETE ON memes BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';INSERT OR REPLACE INTO catalog_removed (seq, media_id) VALUES ((SELECT value FROM catalog_state WHERE key = 'seq'), OLD.id);DELETE FROM catalog_removed WHERE seq <= (SELECT value FROM catalog_state WHERE key = 'seq') - 1000000; END;
CREATE TRIGGER media_vectors_seq_insert AFTER INSERT ON media_vectors BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';UPDATE memes SET changed_seq = (SELECT value FROM catalog_state WHERE key = 'seq') WHERE id = NEW.media_id; END;
CREATE TRIGGER media_vectors_seq_update AFTER UPDATE ON media_vectors BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';UPDATE memes SET changed_seq = (SELECT value FROM catalog_state WHERE key = 'seq') WHERE id = NEW.media_id; END;
CREATE TRIGGER media_vectors_seq_delete AFTER DELETE ON media_vectors BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';UPDATE memes SET changed_seq = (SELECT value FROM catalog_state WHERE key = 'seq') WHERE id = OLD.media_id; END;
CREATE TRIGGER faces_seq_insert AFTER INSERT ON faces BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'faces'; END;
CREATE TRIGGER faces_seq_update AFTER UPDATE ON faces BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'faces'; END;
CREATE TRIGGER faces_seq_delete AFTER DELETE ON faces BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'faces'; END;
CREATE TRIGGER count_items_insert AFTER INSERT ON memes BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'items'; END;
CREATE TRIGGER count_items_delete AFTER DELETE ON memes BEGIN UPDATE catalog_state SET value = value - 1 WHERE key = 'items'; END;
CREATE TRIGGER count_vectors_insert AFTER INSERT ON media_vectors WHEN COALESCE(length(NEW.embedding), 0) > 0 BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'with_vector'; END;
CREATE TRIGGER count_vectors_delete AFTER DELETE ON media_vectors WHEN COALESCE(length(OLD.embedding), 0) > 0 BEGIN UPDATE catalog_state SET value = value - 1 WHERE key = 'with_vector'; END;
CREATE TRIGGER count_vectors_update AFTER UPDATE OF embedding ON media_vectors BEGIN UPDATE catalog_state SET value = value + (COALESCE(length(NEW.embedding), 0) > 0) - (COALESCE(length(OLD.embedding), 0) > 0) WHERE key = 'with_vector'; END;
CREATE TRIGGER origins_seq_memes_insert AFTER INSERT ON memes WHEN COALESCE(NEW.source_path, '') != '' BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_memes_update AFTER UPDATE OF source_path ON memes BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_memes_delete AFTER DELETE ON memes WHEN COALESCE(OLD.source_path, '') != '' BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TABLE source_albums (album TEXT NOT NULL, media_id INTEGER NOT NULL, PRIMARY KEY (album, media_id)) WITHOUT ROWID;
CREATE TABLE source_albums_queue (media_id INTEGER PRIMARY KEY);
CREATE TRIGGER source_albums_memes_insert AFTER INSERT ON memes WHEN COALESCE(NEW.source_path, '') != '' BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (NEW.id); END;
CREATE TRIGGER source_albums_memes_update AFTER UPDATE OF source_path, id ON memes BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (OLD.id); INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (NEW.id); END;
CREATE TRIGGER source_albums_memes_delete AFTER DELETE ON memes BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (OLD.id); END;
CREATE TABLE media_translations (media_id INTEGER PRIMARY KEY, language TEXT NOT NULL, descricao TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '');
CREATE TABLE translation_queue (media_id INTEGER PRIMARY KEY);
CREATE TRIGGER translation_queue_insert AFTER INSERT ON memes BEGIN INSERT OR IGNORE INTO translation_queue (media_id) VALUES (new.id); END;
CREATE TRIGGER translation_queue_annotation AFTER UPDATE OF descricao_ia, tags ON memes WHEN old.descricao_ia IS NOT new.descricao_ia OR old.tags IS NOT new.tags BEGIN INSERT OR IGNORE INTO translation_queue (media_id) VALUES (new.id); END;
CREATE TRIGGER translation_queue_delete AFTER DELETE ON memes BEGIN DELETE FROM media_translations WHERE media_id = old.id; DELETE FROM translation_queue WHERE media_id = old.id; END;
CREATE TABLE media_text_state (seq INTEGER);
CREATE VIRTUAL TABLE media_text USING fts5(arquivo, texto_extraido, descricao_ia, tags, descricao_traduzida, tags_traduzidas, objects, style, source_work, humor, context, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2');
/* media_text(arquivo,texto_extraido,descricao_ia,tags,descricao_traduzida,tags_traduzidas,objects,style,source_work,humor,context) */
CREATE TABLE applied_repairs (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE sync_changes (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL, operation TEXT NOT NULL, revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE TABLE sync_uploads (
        id TEXT PRIMARY KEY, device_id TEXT NOT NULL, filename TEXT NOT NULL,
        expected_size INTEGER NOT NULL, expected_hash TEXT NOT NULL, received_size INTEGER NOT NULL DEFAULT 0,
        captured_at TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, temp_path TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, source_id TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '', source_relative_path TEXT NOT NULL DEFAULT '', source_volume TEXT NOT NULL DEFAULT '', source_media_store_id TEXT NOT NULL DEFAULT '', source_generation INTEGER NOT NULL DEFAULT 0, source_media_kind TEXT NOT NULL DEFAULT '', client_upload_id TEXT, final_path TEXT NOT NULL DEFAULT '', processing_lease_token TEXT, processing_lease_until TEXT NOT NULL DEFAULT '', processing_attempts INTEGER NOT NULL DEFAULT 0, processing_next_attempt_at TEXT NOT NULL DEFAULT '');
CREATE TABLE device_sources (
        device_id TEXT NOT NULL, source_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
        relative_path TEXT NOT NULL DEFAULT '', volume TEXT NOT NULL DEFAULT '',
        media_kind TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
        PRIMARY KEY (device_id, source_id));
CREATE TABLE media_origins (
        media_id INTEGER NOT NULL, device_id TEXT NOT NULL, source_id TEXT NOT NULL,
        media_store_id TEXT NOT NULL DEFAULT '', source_generation INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (media_id, device_id, source_id, media_store_id),
        FOREIGN KEY (media_id) REFERENCES memes(id) ON DELETE CASCADE);
CREATE TABLE sync_processing_leases (
        lock_name TEXT PRIMARY KEY, owner_token TEXT NOT NULL,
        lease_until TEXT NOT NULL);
CREATE INDEX idx_sync_changes_sequence ON sync_changes(sequence);
CREATE INDEX idx_sync_changes_entity ON sync_changes(entity_type, entity_id, sequence);
CREATE INDEX idx_media_origins_source ON media_origins(device_id, source_id);
CREATE INDEX idx_sync_uploads_state ON sync_uploads(state);
CREATE INDEX idx_sync_uploads_hash_state ON sync_uploads(expected_hash, state);
CREATE INDEX idx_sync_uploads_final_path ON sync_uploads(final_path);
CREATE UNIQUE INDEX idx_sync_uploads_client_id
        ON sync_uploads(device_id, client_upload_id)
        WHERE client_upload_id IS NOT NULL;
CREATE TABLE library_storage_usage (
        id INTEGER PRIMARY KEY CHECK (id = 1), bytes INTEGER NOT NULL);
CREATE TRIGGER iris_library_usage_insert
        AFTER INSERT ON memes
        BEGIN
            UPDATE library_storage_usage
            SET bytes = bytes + MAX(COALESCE(NEW.file_size, 0), 0)
            WHERE id = 1;
        END;
CREATE TRIGGER iris_library_usage_delete
        AFTER DELETE ON memes
        BEGIN
            UPDATE library_storage_usage
            SET bytes = MAX(0, bytes - MAX(COALESCE(OLD.file_size, 0), 0))
            WHERE id = 1;
        END;
CREATE TRIGGER iris_library_usage_update
        AFTER UPDATE OF file_size ON memes
        BEGIN
            UPDATE library_storage_usage
            SET bytes = MAX(
                0,
                bytes - MAX(COALESCE(OLD.file_size, 0), 0)
                      + MAX(COALESCE(NEW.file_size, 0), 0)
            )
            WHERE id = 1;
        END;
CREATE TRIGGER origins_seq_media_origins_insert AFTER INSERT ON media_origins BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_media_origins_update AFTER UPDATE ON media_origins BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_media_origins_delete AFTER DELETE ON media_origins BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_device_sources_insert AFTER INSERT ON device_sources BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_device_sources_update AFTER UPDATE ON device_sources BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER origins_seq_device_sources_delete AFTER DELETE ON device_sources BEGIN UPDATE catalog_state SET value = value + 1 WHERE key = 'origins'; END;
CREATE TRIGGER source_albums_media_origins_insert AFTER INSERT ON media_origins BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (NEW.media_id); END;
CREATE TRIGGER source_albums_media_origins_update AFTER UPDATE ON media_origins BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (OLD.media_id); INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (NEW.media_id); END;
CREATE TRIGGER source_albums_media_origins_delete AFTER DELETE ON media_origins BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) VALUES (OLD.media_id); END;
CREATE TRIGGER source_albums_device_sources_insert AFTER INSERT ON device_sources BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) SELECT media_id FROM media_origins WHERE device_id = NEW.device_id AND source_id = NEW.source_id; END;
CREATE TRIGGER source_albums_device_sources_update AFTER UPDATE ON device_sources WHEN OLD.relative_path IS NOT NEW.relative_path OR OLD.device_id IS NOT NEW.device_id OR OLD.source_id IS NOT NEW.source_id BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) SELECT media_id FROM media_origins WHERE device_id = OLD.device_id AND source_id = OLD.source_id; INSERT OR IGNORE INTO source_albums_queue (media_id) SELECT media_id FROM media_origins WHERE device_id = NEW.device_id AND source_id = NEW.source_id; END;
CREATE TRIGGER source_albums_device_sources_delete AFTER DELETE ON device_sources BEGIN INSERT OR IGNORE INTO source_albums_queue (media_id) SELECT media_id FROM media_origins WHERE device_id = OLD.device_id AND source_id = OLD.source_id; END;
CREATE TABLE catalog_marks (name TEXT PRIMARY KEY, seq INTEGER NOT NULL, token INTEGER NOT NULL);
CREATE TABLE favorites (
    meme_id INTEGER PRIMARY KEY REFERENCES memes(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL
);
